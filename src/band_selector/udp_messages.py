__author__ = 'J. B. Otterson'
__copyright__ = """
Copyright 2025, 2026, J. B. Otterson N1KDO.
Redistribution and use in source and binary forms, with or without modification, 
are permitted provided that the following conditions are met:
  1. Redistributions of source code must retain the above copyright notice, 
     this list of conditions and the following disclaimer.
  2. Redistributions in binary form must reproduce the above copyright notice, 
     this list of conditions and the following disclaimer in the documentation 
     and/or other materials provided with the distribution.
THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND 
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT,
INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, 
DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE 
OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED
OF THE POSSIBILITY OF SUCH DAMAGE.
"""
__version__ = '0.1.4'  # 2026-12-07

import asyncio
import micro_logging as logging
from utils import upython
import select
import socket
from struct import calcsize, pack_into
from ringbuf_queue import RingbufQueue

if not upython:
    def const(i):
        return i


'''
        payload = {'radio_1_antenna': antennas_selected[0],  # is int (0->8), could be uint8
                   'radio_2_antenna': antennas_selected[1],  # is int (0->8), could be uint8
                   'radio_names': config['radio_names'],     # 2x16 char limit from UI
                   'antenna_names': config['antenna_names'], # 8x20 char limit from UI
                   'antenna_bands': config['antenna_bands'], # 8x int, could be uint16
                   'hostname': config['hostname'],           # 64 char limit from UI
                   }
'''
# uint8 uint8 16s 16s 20s 20s 20s 20s 20s 20s 20s 20s HHHHHHHH 64s
STATUS_BROADCAST_FMT = 'BB16s16s20s20s20s20s20s20s20s20sHHHHHHHH64s'
STATUS_BROADCAST_SIZE = calcsize(STATUS_BROADCAST_FMT)
# noinspection PyUnboundLocalVariable
NUM_RADIOS = const(2)   # this is the number of radios, not the size of the radio names, which are 16 chars
NUM_ANTENNAS = const(8)  # this is the number of antennas, not the size of the antenna names, which are 20 chars
RADIO_NAMES_LENGTH = const(16)
ANTENNA_NAMES_LENGTH = const(20)
ANTENNA_BANDS_LENGTH = const(2)  # uint16 -- 2 bytes.
SWITCH_NAME_LENGTH = const(64)  #TODO: this should be 32, that is the max size defined in utils.py is_hostname()

# offsets into the raw message bytes
BCAST_ANTENNAS_SELECTED_OFFSET = const(0)
BCAST_RADIO_NAMES_OFFSET = const(BCAST_ANTENNAS_SELECTED_OFFSET + 2)
BCAST_ANTENNA_NAMES_OFFSET = const(BCAST_RADIO_NAMES_OFFSET + NUM_RADIOS * RADIO_NAMES_LENGTH)
BCAST_ANTENNA_BANDS_OFFSET = const(BCAST_ANTENNA_NAMES_OFFSET + NUM_ANTENNAS * ANTENNA_NAMES_LENGTH)
BCAST_SWITCH_NAME_OFFSET = const(BCAST_ANTENNA_BANDS_OFFSET + NUM_ANTENNAS * ANTENNA_BANDS_LENGTH)

#offsets into the _MSG_UDP_RESPONSE message payload
MSG_PAYLOAD_ANTENNAS_SELECTED = const(0)
MSG_PAYLOAD_RADIO_NAMES = const(1)
MSG_PAYLOAD_ANTENNA_NAMES = const(2)
MSG_PAYLOAD_ANTENNA_BANDS = const(3)
MSG_PAYLOAD_LENGTH = const(4)

def calculate_broadcast_address(ip_address, netmask):
    # validate quick sanity of inputs
    try:
        ip_parts = [int(x) for x in ip_address.split('.')]
        mask_parts = [int(x) for x in netmask.split('.')]
        if len(ip_parts) != 4 or len(mask_parts) != 4:
            raise ValueError('invalid ip or netmask format')
    except Exception as ex:
        logging.error('calculate_broadcast_address: invalid input: %s' % ex, 'udp_messages:calculate_broadcast_address')
        raise

    ip_int = sum([int(x) << 8 * i for i, x in enumerate(reversed(ip_address.split('.')))])
    mask_int = sum([int(x) << 8 * i for i, x in enumerate(reversed(netmask.split('.')))])
    mask_mask = mask_int ^ 0xffffffff
    bcast_int = ip_int | mask_mask
    bcast_addr = ".".join(map(str, [
        ((bcast_int >> 24) & 0xff),
        ((bcast_int >> 16) & 0xff),
        ((bcast_int >> 8) & 0xff),
        (bcast_int & 0xff),
    ]))
    return bcast_addr


def _fit_and_encode(s, length):
    """Encode string to bytes, truncate or pad with NUL to length."""
    if s is None:
        s = bytes(length)
    else:
        if isinstance(s, str):
            s = s.encode('utf-8', 'ignore')
    if len(s) > length:
        s = s[0:length]
    if len(s) < length:
        s = s + (b'\x00' * (length - len(s)))
    return s


def _compare_byte_range(buf1, buf2, start: int, length: int):
    end = start + length
    i = start
    while i < end:
        if buf1[i] != buf2[i]:
            return False
        i += 1
    return True


def _extract_bytes(buf, start: int, length: int):
    end = start + length - 1
    while end >= start and buf[end] == 0:
        end -= 1
    return bytes(buf[start:end+1])


def _extract_list(buf, start: int, length: int, qty: int):
    l = []
    for i in range(0,qty):
        l.append(_extract_bytes(buf, start, length))
        start += length
    return l

def _extract_list_uints(buf, start: int, qty: int):
    l = []
    for i in range(0, qty):
        uint = buf[start] + buf[start + 1] * 256
        l.append(uint)
        start += 2
    return l


class SendBroadcasts:
    """
    class to send UDP status datagrams
    """

    def __init__(self, target_ip, target_port, config: dict, antennas_selected: list):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sockaddr = socket.getaddrinfo(target_ip, target_port)[0][-1]
        self.config = config
        self.antennas_selected = antennas_selected
        self.buf = bytearray(STATUS_BROADCAST_SIZE)
        logging.info('Broadcast address is %s:%s' % (target_ip, target_port), 'udp_messages:SendBroadcasts()')
        logging.info('Starting status broadcasts', 'udp_messages:SendBroadcasts()')
        self.run = True

    def send(self, payload):
        try:
            self.socket.sendto(payload, self.sockaddr)
        except OSError as ose:
            logging.error('UDP Broadcast send failed: OSError %s' % ose, 'udp_messages:send_datagrams')

    async def send_datagrams(self):
        buf = self.buf
        sleep = asyncio.sleep
        # The static fields (radio/antenna names, band masks, hostname) change rarely; cache
        # references to them so the frame is repacked only when one of them actually changes.
        # Only bytes 0 and 1 (the selected antennas) vary on a normal tick.
        cached_radio_names = None
        cached_antenna_names = None
        cached_antenna_bands = None
        cached_hostname = None
        while self.run:
            radio_names = self.config['radio_names']
            antenna_names = self.config['antenna_names']
            antenna_bands = self.config['antenna_bands']
            antennas_selected = self.antennas_selected
            hostname = self.config['hostname']
            try:
                if (radio_names is not cached_radio_names or antenna_names is not cached_antenna_names or
                        antenna_bands is not cached_antenna_bands or hostname is not cached_hostname):
                    pack_into(STATUS_BROADCAST_FMT, buf, 0,
                              0,
                              0,
                              _fit_and_encode(radio_names[0] if len(radio_names) > 0 else '', 16),
                              _fit_and_encode(radio_names[1] if len(radio_names) > 1 else '', 16),
                              _fit_and_encode(antenna_names[0] if len(antenna_names) > 0 else '', 20),
                              _fit_and_encode(antenna_names[1] if len(antenna_names) > 1 else '', 20),
                              _fit_and_encode(antenna_names[2] if len(antenna_names) > 2 else '', 20),
                              _fit_and_encode(antenna_names[3] if len(antenna_names) > 3 else '', 20),
                              _fit_and_encode(antenna_names[4] if len(antenna_names) > 4 else '', 20),
                              _fit_and_encode(antenna_names[5] if len(antenna_names) > 5 else '', 20),
                              _fit_and_encode(antenna_names[6] if len(antenna_names) > 6 else '', 20),
                              _fit_and_encode(antenna_names[7] if len(antenna_names) > 7 else '', 20),
                              int(antenna_bands[0]) if len(antenna_bands) > 0 else 0,
                              int(antenna_bands[1]) if len(antenna_bands) > 1 else 0,
                              int(antenna_bands[2]) if len(antenna_bands) > 2 else 0,
                              int(antenna_bands[3]) if len(antenna_bands) > 3 else 0,
                              int(antenna_bands[4]) if len(antenna_bands) > 4 else 0,
                              int(antenna_bands[5]) if len(antenna_bands) > 5 else 0,
                              int(antenna_bands[6]) if len(antenna_bands) > 6 else 0,
                              int(antenna_bands[7]) if len(antenna_bands) > 7 else 0,
                              _fit_and_encode(hostname, 64))
                    cached_radio_names = radio_names
                    cached_antenna_names = antenna_names
                    cached_antenna_bands = antenna_bands
                    cached_hostname = hostname
                buf[0] = int(antennas_selected[0])
                buf[1] = int(antennas_selected[1])
                # send the raw buffer
                self.send(buf)
            except Exception as ex:
                logging.exception('UDP Broadcast pack or send failed', 'udp_messages:send_datagrams', ex)
            await sleep(1.0)

    def stop(self):
        self.run = False
        try:
            self.socket.close()
        except Exception:
            pass


class ReceiveBroadcasts:
    """
    class that receives antenna control UDP messages from BandSelectors.
    """

    def __init__(self, receive_ip, receive_port, message_queue: RingbufQueue, message_id: int, switch_name: bytes):
        self.receive_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.receive_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.msgq = message_queue
        self.msgid = message_id
        self._switch_name = switch_name
        self.buf = bytearray(STATUS_BROADCAST_SIZE)
        self.last_buf = bytearray(STATUS_BROADCAST_SIZE)

        self.run = True
        self.invalidate()

        try:
            sockaddr = socket.getaddrinfo(receive_ip, receive_port)[0][-1]
            self.receive_socket.bind(sockaddr)
            self.receive_socket.settimeout(0)
            logging.info('Listening on %s:%s' % (receive_ip, receive_port), 'udp_messages:ReceiveBroadcasts.init')
            logging.info('Listening for status broadcasts', 'udp_messages:ReceiveBroadcasts.init')
        except Exception as exc:
            logging.exception('problem setting up socket', 'udp_messages:ReceiveBroadcasts.init', exc_info=exc)
            self.run = False
            try:
                self.receive_socket.close()
            except Exception:
                pass

    def invalidate(self):
        """
        invalidate the cached last message.
        """
        self.last_buf[:STATUS_BROADCAST_SIZE] = b'\0' * STATUS_BROADCAST_SIZE
        self.last_buf[0] = 15  # force impossible value.

    def set_switch_name(self, name: bytes):
        """
        Update the expected switch name (e.g. changed via the API) and force
        re-validation of the next datagram.
        """
        self._switch_name = name
        self.invalidate()

    async def wait_for_datagram(self):
        while self.run:
            ready, _, _ = select.select([self.receive_socket], [], [], 0)
            if ready:
                try:
                    bytes_in = self.receive_socket.readinto(self.buf)
                    if bytes_in != STATUS_BROADCAST_SIZE:
                        if logging.should_log(logging.WARNING):
                            logging.warning('received %d but expected %d bytes.' % (bytes_in, STATUS_BROADCAST_SIZE),
                                            'udp_messages:ReceiveBroadcasts:wait_for_datagram')
                    else:
                        # ALWAYS extract the switch name because if that does not match, there is no point in parsing the rest of the message
                        switch_name = _extract_bytes(self.buf, BCAST_SWITCH_NAME_OFFSET, SWITCH_NAME_LENGTH)

                        if switch_name == self._switch_name:
                            payload = [[],[],[],[]]
                            changed = False

                            if not _compare_byte_range(self.buf, self.last_buf, BCAST_ANTENNAS_SELECTED_OFFSET, 2):
                                antennas_selected = [self.buf[0], self.buf[1]]
                                payload[MSG_PAYLOAD_ANTENNAS_SELECTED] = antennas_selected
                                changed = True

                            if not _compare_byte_range(self.buf, self.last_buf, BCAST_RADIO_NAMES_OFFSET, 2 * RADIO_NAMES_LENGTH):
                                radio_names = _extract_list(self.buf, BCAST_RADIO_NAMES_OFFSET, RADIO_NAMES_LENGTH, NUM_RADIOS)
                                payload[MSG_PAYLOAD_RADIO_NAMES] = radio_names
                                changed = True

                            if not _compare_byte_range(self.buf, self.last_buf, BCAST_ANTENNA_NAMES_OFFSET, NUM_ANTENNAS * ANTENNA_NAMES_LENGTH):
                                antenna_names = _extract_list(self.buf, BCAST_ANTENNA_NAMES_OFFSET, ANTENNA_NAMES_LENGTH, NUM_ANTENNAS)
                                payload[MSG_PAYLOAD_ANTENNA_NAMES] = antenna_names
                                changed = True

                            if not _compare_byte_range(self.buf, self.last_buf, BCAST_ANTENNA_BANDS_OFFSET, NUM_ANTENNAS * ANTENNA_BANDS_LENGTH):
                                antenna_bands = _extract_list_uints(self.buf, BCAST_ANTENNA_BANDS_OFFSET, NUM_ANTENNAS)
                                payload[MSG_PAYLOAD_ANTENNA_BANDS] = antenna_bands
                                changed = True

                            if changed:
                                msg = (self.msgid, payload)
                                await self.msgq.put(msg)
                                self.last_buf[:STATUS_BROADCAST_SIZE] = self.buf
                            else:
                                # alive heartbeat, no content change
                                await self.msgq.put((self.msgid, None))
                        else:
                            if logging.should_log(logging.DEBUG):
                                logging.debug(f'unexpected msg_switch_name {switch_name}, want switch_name {self._switch_name}',
                                                'udp_messages:ReceiveBroadcasts:wait_for_datagram')
                except Exception as exc:
                    logging.exception('problem receiving datagram',
                                      'udp_messages:ReceiveBroadcasts:wait_for_datagram', exc_info=exc)
            else:
                await asyncio.sleep(0.1)


    def stop(self):
        self.run = False
        try:
            self.receive_socket.close()
        except Exception:
            pass
