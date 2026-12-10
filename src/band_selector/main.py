#
# main.py -- this is the Raspberry Pi Pico W Band Selector controller.
#

__author__ = 'J. B. Otterson'
__copyright__ = 'Copyright 2022, 2026 J. B. Otterson N1KDO.'
__version__ = '0.1.35'  # 2026-12-07

#
# Copyright 2022, 2026 J. B. Otterson N1KDO.
#
# Redistribution and use in source and binary forms, with or without modification,
# are permitted provided that the following conditions are met:
#
#  1. Redistributions of source code must retain the above copyright notice,
#     this list of conditions and the following disclaimer.
#  2. Redistributions in binary form must reproduce the above copyright notice,
#     this list of conditions and the following disclaimer in the documentation
#     and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
# ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
# IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT,
# INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
# BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
# LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE
# OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED
# OF THE POSSIBILITY OF SUCH DAMAGE.

import asyncio
import gc
import os
import sys
import time

from alcd import LCD
from button import Button
from config_data import ConfigData
from fourbits import FourBits
from gpio_pin import GPIO_Pin
from http_server import (HttpServer,
                         HTTP_STATUS_OK,
                         HTTP_STATUS_MOVED_PERMANENTLY,
                         HTTP_STATUS_BAD_REQUEST,
                         HTTP_VERB_GET,
                         HTTP_VERB_POST)

import micro_logging as logging
from ntp import get_ntp_time
from ringbuf_queue import RingbufQueue
import timer_manager
from udp_messages import (calculate_broadcast_address, ReceiveBroadcasts,
                          NUM_RADIOS, NUM_ANTENNAS,
                          MSG_PAYLOAD_ANTENNAS_SELECTED, MSG_PAYLOAD_ANTENNA_BANDS, MSG_PAYLOAD_RADIO_NAMES,
                          MSG_PAYLOAD_ANTENNA_NAMES, MSG_PAYLOAD_LENGTH)

from utils import milliseconds, elapsed_ms, upython, safe_int, safe_bool, num_bits_set, is_ipv4, is_hostname

if upython:
    import machine
    from picow_network import PicowNetwork
    try:
        from watchdog import Watchdog
    except ImportError:
        pass
    picow_network: PicowNetwork | None = None
else:
    from not_machine import machine
    picow_network: None = None


    def const(i):  # support micropython const() in cpython
        return i

import uaiohttpclient as aiohttp

BANDS = (b'NoBand', b'160M', b'80M', b'60M', b'40M', b'30M', b'20M', b'17M',
         b'15M', b'12M', b'10M', b'6M', b'2M', b'70cm', b'NoBand', b'NoBand')
MASKS = (0x0000, 0x0001, 0x0002, 0x0004, 0x0008, 0x0010, 0x0020, 0x0040, 0x0080, 0x0100, 0x0200, 0x0400, 0x800, 0x1000,
         0x0000, 0x0000)
# noinspection PyUnboundLocalVariable
_MIN_BAND = const(1)
_MAX_BAND = const(13)

# this list maps band indexes to the value of the 4-bit band select outputs.
# there are 11 valid outputs, 0000 -> 1010 (0-10), the other five map to NO BAND (0)
ELECRAFT_BAND_MAP = (3,  # 0000 -> 60M
                     1,  # 0001 -> 160M
                     2,  # 0010 -> 80M
                     4,  # 0011 -> 40M
                     5,  # 0100 -> 30M
                     6,  # 0101 -> 20M
                     7,  # 0110 -> 17M
                     8,  # 0111 -> 15M
                     9,  # 1000 -> 12M
                     10,  # 1001 -> 10M
                     11,  # 1010 ->  6M
                     0,  # 1011 -> invalid
                     0,  # 1100 -> invalid
                     0,  # 1101 -> invalid
                     0,  # 1110 -> invalid
                     0,  # 1111 -> invalid
                     )

# message IDs
_MSG_BTN_1 = const(1)
_MSG_BTN_2 = const(2)
_MSG_BTN_3 = const(3)
_MSG_BTN_4 = const(4)
_MSG_POWER_SENSE = const(10)
_MSG_NETWORK_CHANGE = const(20)
_MSG_NETWORK_UPDOWN = const(50)
_MSG_LCD_LINE0 = const(90)
_MSG_LCD_LINE1 = const(91)
_MSG_BAND_CHANGE = const(100)
_MSG_ANTENNA_RESPONSE = const(202)
_MSG_DATAGRAM_RECEIVED = const(203)
_MSG_UDP_TIMEOUT = const(204)

# http api status for failures
_API_STATUS_TIMEOUT = const(-1)
_API_STATUS_ERROR = const(-2)
_API_STATUS_READ_ERROR = const(-3)

# seconds to wait for an HTTP response from the antenna switch before declaring
# a timeout.  UDP confirmation can release TX inhibit while a request is still
# pending, so a generous value costs little (see _MAX_ANTENNA_REQUEST_RETRIES).
_API_RESPONSE_TIMEOUT = 1.0

# api response latency (ms) worth calling out at info level; faster responses
# are logged at debug only.
_SLOW_API_RESPONSE_MS = const(300)

# retries of the select_antenna API call after a timeout, per band/antenna
# selection (total attempts = 1 + this).  The periodic UDP status broadcast
# remains the authority on whether the switch is alive.
_MAX_ANTENNA_REQUEST_RETRIES = const(2)

# set up message queue
msgq = RingbufQueue(32)

# other I/O setup
onboard = machine.Pin('LED', machine.Pin.OUT, value=1)  # turn on right away
inhibit_led = machine.Pin(0, machine.Pin.OUT, value=0)  # Red "inhibit" LED on GPIO0 / pin 1
diag_led = machine.Pin(14, machine.Pin.OUT, value=0)  # diagnostic LED on GPIO14 / pin 19

# push buttons on display board on GPIO10-13
sw1 = machine.Pin(13, machine.Pin.IN, machine.Pin.PULL_UP)  # mode button input on GPIO13 / pin 17
sw2 = machine.Pin(12, machine.Pin.IN, machine.Pin.PULL_UP)  # mode button input on GPIO12 / pin 16
sw3 = machine.Pin(11, machine.Pin.IN, machine.Pin.PULL_UP)  # mode button input on GPIO11 / pin 15
sw4 = machine.Pin(10, machine.Pin.IN, machine.Pin.PULL_UP)  # mode button input on GPIO10 / pin 14

Button(sw1, msgq, (_MSG_BTN_1, 0), (_MSG_BTN_1, 1))  # SW1
Button(sw2, msgq, (_MSG_BTN_2, 0), (_MSG_BTN_2, 1))
Button(sw3, msgq, (_MSG_BTN_3, 0), (_MSG_BTN_3, 1))
Button(sw4, msgq, (_MSG_BTN_4, 0), (_MSG_BTN_4, 1))  # SW 4

# LCD display on display board on GPIO pins
# RW is hardwired to GPIO7,
machine.Pin(7, machine.Pin.OUT, value=0)  # this is the RW pin, hold it low.
back_light = machine.Pin(9, machine.Pin.OUT, value=1)  # GPIO9/pin 12, this is the backlight, so I can blink it.
lcd = LCD((8, 6, 5, 4, 3, 2), cols=20)

# radio interface on GPIO15-22
# auxbus = machine.Pin(15, machine.Pin.IN, machine.Pin.PULL_UP)  # AUXBUS data input on GPIO15 (maybe)
inhibit_pin = machine.Pin(16, machine.Pin.OUT, value=0)  # TX inhibit control on GPIO16

band0 = machine.Pin(17, machine.Pin.IN, machine.Pin.PULL_UP)  # BAND0 data input on GPIO17
band1 = machine.Pin(18, machine.Pin.IN, machine.Pin.PULL_UP)  # BAND1 data input on GPIO18
band2 = machine.Pin(19, machine.Pin.IN, machine.Pin.PULL_UP)  # BAND2 data input on GPIO19
band3 = machine.Pin(20, machine.Pin.IN, machine.Pin.PULL_UP)  # BAND3 data input on GPIO20
band_detector = FourBits([band3, band2, band1, band0], msgq, (_MSG_BAND_CHANGE, 0))
poweron_pin = machine.Pin(21, machine.Pin.OUT, value=0)  # power on control on GPIO21
powersense = machine.Pin(22, machine.Pin.IN, machine.Pin.PULL_UP)  # power sense input on GPIO22
GPIO_Pin(powersense, msgq, (_MSG_POWER_SENSE, 0), (_MSG_POWER_SENSE, 1))

timer_mgr = timer_manager.TimerManager()
udp_timeout_timer = -1

CONTENT_DIR = 'content/'

DEFAULT_SECRET = 'selector'
DEFAULT_SSID = 'selector'
DEFAULT_WEB_PORT = 80

# globals...
keep_running = True
current_antenna = -1  # the current antenna assigned to the radio
requested_antenna = -1  # last antenna number asked of the switch (-1 = nothing requested)
current_antenna_name = b'Unknown Antenna'
current_band_number = 0
radio_name = b'Unknown Rig'
antenna_names = []
antenna_bands = []
band_antennae = []  # list of antennas that could work on the current band.
network_connected = False
radio_number = 0
radio_power = False
antenna_request_tries = 0  # timeouts seen for the current antenna selection
switch_connected = False
switch_host = None
switch_name = b''
switch_timeouts = 0
receive_broadcasts = None
broadcast_receiver_task = None

# well-loved status messages
ui_pages = [[b'', b''], [b'', b'']]

# UI state machine data
_RADIO_DATA_PAGE = const(0)
_NETWORK_DATA_PAGE = const(1)

ui_page = _RADIO_DATA_PAGE
current_antenna_list_index = 0

config = ConfigData()

# http server
http_server = HttpServer(content_dir=CONTENT_DIR)


async def set_rtc_time():
    if picow_network is not None and time.time() < 1700000000:
        await get_ntp_time(dns_servers=picow_network.get_dns_servers())


async def api_response(resp, msg, q):
    """
    function waits for API response, enqueues message containing response
    :param resp: the HTTP response data from the API call
    :param msg: a "prototype" for the message to be returned.  a 2-tuple, (MSG_ID, payload)
    :param q: the message queue on which to enqueue the message
    :return: None
    """
    status = msg[1][0]
    try:
        payload = await resp.read()
    except Exception as ex:
        logging.exception('did not read payload', 'main:api_response', ex)
        payload = b'api read error'
        status = _API_STATUS_READ_ERROR
    if logging.should_log(logging.DEBUG):
        logging.debug(f'api call returned {payload}', 'main:api_response')
    data = (status, payload)  # copy the existing http status from the msg tuple
    new_msg = (msg[0], data)
    await q.put(new_msg)


async def call_api(url, msg, q):
    if logging.should_log(logging.DEBUG):
        logging.debug(f'calling api {url}', 'main:call_api')
    if upython and logging.should_log(logging.DEBUG):
        free = gc.mem_free()
        alloc = gc.mem_alloc()
        pct_free = free / (free + alloc) * 100
        logging.debug(f'{alloc} allocated, {free} free {pct_free:6.2f}% free.', 'main:call_api')
    t0 = milliseconds()
    try:
        resp = await asyncio.wait_for(aiohttp.request(b"GET", url), _API_RESPONSE_TIMEOUT)
    except asyncio.TimeoutError:  # as ex:
        dt = elapsed_ms(t0)
        errmsg = b'timed out on api call to "%s" after %d ms' % (url, dt)
        logging.warning(errmsg, 'main:call_api')
        msg = (msg[0], (_API_STATUS_TIMEOUT, errmsg))
        await q.put(msg)
    except Exception as ex:
        dt = elapsed_ms(t0)
        errmsg = b'failed to execute api call to "%s" after %d ms' % (url, dt)
        logging.exception(errmsg, 'main:call_api', ex)
        msg = (msg[0], (_API_STATUS_ERROR, errmsg))
        await q.put(msg)
    else:
        http_status = resp.status
        dt = elapsed_ms(t0)
        if dt >= _SLOW_API_RESPONSE_MS:
            logging.info(f'api call to {url} returned {http_status} after {dt} ms (slow)', 'main:call_api')
        elif logging.should_log(logging.DEBUG):
            logging.debug(f'api call to {url} returned {http_status} after {dt} ms', 'main:call_api')
        msg = (msg[0], (http_status, b'no response'))
        asyncio.create_task(api_response(resp, msg, q))


async def call_select_antenna_api(new_antenna, msg, q):
    global requested_antenna
    if logging.should_log(logging.INFO):
        logging.info(f'requesting antenna {new_antenna}', 'main:call_select_antenna_api')
    requested_antenna = new_antenna
    url = b'http://%s/api/select_antenna?radio=%d&antenna=%d' % (switch_host, radio_number, new_antenna)
    asyncio.create_task(call_api(url, msg, q))


@http_server.route(b'/')
async def slash_callback(http, verb, args, reader, writer, request_headers=None):  # callback for '/'
    http_status = HTTP_STATUS_MOVED_PERMANENTLY
    bytes_sent = await http.send_simple_response(writer, http_status, None, None, [b'Location: /status.html'])
    return bytes_sent, http_status


@http_server.route(b'/api/config')
async def api_config_callback(http, verb, args, reader, writer, request_headers=None):  # callback for '/api/config'
    global config, switch_host, switch_name, radio_number
    if verb == HTTP_VERB_GET:
        response = config.get_data().copy()
        # response.pop('secret')  # do not return the secret
        response['secret'] = ''  # do not return the actual secret
        http_status = HTTP_STATUS_OK
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_APP_JSON, response)
    elif verb == HTTP_VERB_POST:
        errors = False
        problems = []
        log_level = args.get('log_level')
        if log_level is not None:
            log_level = log_level.strip().upper()
            if log_level in ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL', 'NOTHING']:
                config['log_level'] = log_level
                logging.set_level(log_level)
            else:
                errors = True
                problems.append('log_level')
        web_port = args.get('web_port')
        if web_port is not None:
            web_port_int = safe_int(web_port, -2)
            if 1 <= web_port_int <= 65535:
                config['web_port'] = web_port_int
            else:
                errors = True
                problems.append('web_port')
        ssid = args.get('SSID')
        if ssid is not None:
            if 0 < len(ssid) <= 32:
                config['SSID'] = ssid
            else:
                errors = True
                problems.append('ssid')
        secret = args.get('secret')
        if secret is not None and len(secret) > 0:
            if 8 <= len(secret) < 64:
                config['secret'] = secret
            else:
                errors = True
                problems.append('secret')
        hostname = args.get('hostname')
        if hostname is not None:
            hostname = hostname.strip()
            if is_hostname(hostname):
                config['hostname'] = hostname
            else:
                errors = True
                problems.append('hostname')
        dhcp_arg = args.get('dhcp')
        if dhcp_arg is not None:
            dhcp = safe_bool(dhcp_arg)
            if dhcp is None:
                errors = True
                problems.append('dhcp')
            else:
                config['dhcp'] = dhcp
        if not config.get('dhcp', True):
            ip_address = args.get('ip_address')
            if ip_address is not None:
                ip_address = ip_address.strip()
                if is_ipv4(ip_address):
                    config['ip_address'] = ip_address
                else:
                    errors = True
                    problems.append('ip_address')
            netmask = args.get('netmask')
            if netmask is not None:
                netmask = netmask.strip()
                if is_ipv4(netmask):
                    config['netmask'] = netmask
                else:
                    errors = True
                    problems.append('netmask')
            gateway = args.get('gateway')
            if gateway is not None:
                gateway = gateway.strip()
                if is_ipv4(gateway):
                    config['gateway'] = gateway
                else:
                    errors = True
                    problems.append('gateway')
            dns_server = args.get('dns_server')
            if dns_server is not None:
                dns_server = dns_server.strip()
                if is_ipv4(dns_server):
                    config['dns_server'] = dns_server
                else:
                    errors = True
                    problems.append('dns_server')
        # switch_ip is the IP address or hostname of the switch, used to make API calls to the switch
        switch_ip = args.get('switch_ip')
        if switch_ip is not None:
            switch_ip = switch_ip.strip()
            # the switch may be addressed by hostname (default 'ant-switch.local') or IP.
            if is_hostname(switch_ip):
                switch_host = switch_ip.encode()
                config['switch_ip'] = switch_ip
            else:
                errors = True
                problems.append('switch_ip')
        # switch_name is the name of the switch, used to identify the UDP messages from the switch
        switch_name_arg = args.get('switch_name')
        if switch_name_arg is not None:
            switch_name_arg = switch_name_arg.strip()
            if is_hostname(switch_name_arg):
                config['switch_name'] = switch_name_arg
                switch_name = config.get_bytes('switch_name')
                if receive_broadcasts is not None:
                    receive_broadcasts.set_switch_name(switch_name)
            else:
                errors = True
                problems.append('switch_name')
        cfg_auto_on = args.get('auto_on')
        if cfg_auto_on is not None:
            auto_on = safe_bool(cfg_auto_on)
            if auto_on is None:
                errors = True
                problems.append('auto_on')
            else:
                config['auto_on'] = auto_on
        cfg_radio_number = args.get('radio_number')
        if cfg_radio_number is not None:
            cfg_radio_number = safe_int(cfg_radio_number, -1)
            if 1 <= cfg_radio_number <= 2:
                radio_number = cfg_radio_number
                config['radio_number'] = cfg_radio_number
            else:
                errors = True
                problems.append('radio_number')
        if not errors:
            response = b'ok\r\n'
            http_status = HTTP_STATUS_OK
            bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
        else:
            response = b'parameter out of range\r\n'
            logging.error(f'problems {problems}', 'main:api_config_callback')
            http_status = HTTP_STATUS_BAD_REQUEST
            bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    else:
        response = b'GET or POST only.'
        http_status = HTTP_STATUS_BAD_REQUEST
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    return bytes_sent, http_status


@http_server.route(b'/api/restart')
async def api_restart_callback(http, verb, args, reader, writer, request_headers=None):
    global keep_running
    config.flush()
    if upython:
        keep_running = False
        response = b'ok\r\n'
        http_status = HTTP_STATUS_OK
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    else:
        http_status = HTTP_STATUS_BAD_REQUEST
        response = b'not permitted except on PICO-W'
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    return bytes_sent, http_status


@http_server.route(b'/api/status')
async def api_status_callback(http, verb, args, reader, writer, request_headers=None):  # '/api/status'
    """
    wants to have message looking like this:
    {"lcd_lines": ["Elecraft K3 No Power","    6 Meter Yagi    "],
    "radio_power": false
    "switch_connected": true
     }
    """
    http_status = HTTP_STATUS_OK
    # let send_simple_response's dict path json.dumps() the payload: the LCD
    # lines carry antenna names from the switch controller that may contain
    # quotes or backslashes and must be escaped.
    r = {
        'lcd_lines': [lcd[0].decode(), lcd[1].decode()],
        'radio_power': radio_power,
        'switch_connected': switch_connected,
    }
    bytes_sent = await http.send_simple_response(writer, http_status, http.CT_APP_JSON, r)

    return bytes_sent, http_status


@http_server.route(b'/api/power_on_radio')
async def api_power_on_radio_callback(http, verb, args, reader, writer, request_headers=None):
    await power_on()
    r = {
        'lcd_lines': [lcd[0].decode(), lcd[1].decode()],
        'radio_power': radio_power,
        'switch_connected': switch_connected,
    }
    http_status = HTTP_STATUS_OK
    bytes_sent = await http.send_simple_response(writer, http_status, http.CT_APP_JSON, r)
    return bytes_sent, http_status


@http_server.route(b'/api/button')
async def api_button_press(http, verb, args, reader, writer, request_headers=None):
    response = b'Invalid button number.\r\n'
    http_status = HTTP_STATUS_BAD_REQUEST
    button = args.get('button')
    if button is not None:
        button_num = safe_int(button, -1)
        if button_num == 1:
            await msgq.put((_MSG_BTN_1, 0))
            http_status = HTTP_STATUS_OK
            response = b'ok\r\n'
        elif button_num == 2:
            await msgq.put((_MSG_BTN_2, 0))
            http_status = HTTP_STATUS_OK
            response = b'ok\r\n'
        elif button_num == 3:
            await msgq.put((_MSG_BTN_3, 0))
            http_status = HTTP_STATUS_OK
            response = b'ok\r\n'
        elif button_num == 4:
            await msgq.put((_MSG_BTN_4, 0))
            http_status = HTTP_STATUS_OK
            response = b'ok\r\n'
    bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    return bytes_sent, http_status


def find_band_antennae(new_band_number: int):
    mask = MASKS[new_band_number]
    candidates = [(num_bits_set(antenna_bands[i]), i)
                  for i in range(len(antenna_bands))
                  if mask & antenna_bands[i]]
    candidates.sort()  # sort by bit-count (fewest shared bands first)
    return [i for _, i in candidates]


def set_inhibit(inhibit):
    inhibit_pin.value(inhibit)
    inhibit_led.value(inhibit)


async def power_on():
    poweron_pin.on()
    await asyncio.sleep(0.1)
    poweron_pin.off()
    await asyncio.sleep(0.5)


async def new_band(new_band_number):
    global antenna_request_tries, band_antennae, current_antenna_list_index, requested_antenna
    if new_band_number == 0:
        # the radio reported a BCD code that maps to no valid band: keep TX
        # inhibited so we never transmit on a band the switch is not routing.
        set_inhibit(1)
        logging.warning('new band with invalid band number')
        return
    # a band change voids any earlier confirmation; only a fresh request followed
    # by a matching UDP broadcast may release TX inhibit.
    requested_antenna = -1
    antenna_request_tries = 0
    logging.info(b'new band: ' + BANDS[new_band_number], 'main:new_band')
    await update_ui_page(_RADIO_DATA_PAGE, b'%s %s' % (radio_name, BANDS[new_band_number]), None)
    set_inhibit(1)
    band_antennae = find_band_antennae(new_band_number)
    if len(band_antennae) == 0:
        current_antenna_list_index = -1
        logging.warning(f'no antenna available for band {BANDS[new_band_number]}', 'main:new_band')
        #                                           '12345678901234567890'
        await update_ui_page(_RADIO_DATA_PAGE, None, '*No Antenna for Band*')
    else:
        if switch_connected:
            logging.info(f'new band: {BANDS[new_band_number]} got band_antennae {band_antennae}', 'main:new_band')
            await update_ui_page(_RADIO_DATA_PAGE, None, b'Requesting Antenna')
            current_antenna_list_index = 0
            await call_select_antenna_api(band_antennae[current_antenna_list_index] + 1,
                                          (_MSG_ANTENNA_RESPONSE, (0, '')), msgq)
        else:
            logging.warning('band changed but switch is not connected', 'main:new_band')
            # do not need to update 'radio' display, it should already indicate that the switch is not connected.


async def change_band_antenna(up=True):
    global antenna_request_tries, current_antenna_list_index
    logging.info(f'change_band_antenna(up={up})', 'main:change_band_antenna')
    if len(band_antennae) <= 1:
        return False
    if up:
        current_antenna_list_index += 1
        if current_antenna_list_index >= len(band_antennae):
            current_antenna_list_index = 0
    else:  # down, yeah
        current_antenna_list_index -= 1
        if current_antenna_list_index < 0:
            current_antenna_list_index = len(band_antennae) - 1
    antenna_request_tries = 0  # fresh budget for this manually selected antenna
    await call_select_antenna_api(band_antennae[current_antenna_list_index] + 1, (_MSG_ANTENNA_RESPONSE, (0, '')), msgq)
    return True


async def update_ui_page(page, line1=None, line2=None):
    global ui_pages
    updated = False
    if 0 <= page < len(ui_pages):
        if isinstance(line1, str):
            logging.warning(f'line1 is str: {line1}', 'main:update_ui_page')
            line1 = line1.encode()
        if isinstance(line2, str):
            logging.warning(f'line2 is str: {line2}', 'main:update_ui_page')
            line2 = line2.encode()
        if line1 is not None and ui_pages[page][0] != line1:
            ui_pages[page][0] = line1
            updated = True
        if line2 is not None and ui_pages[page][1] != line2:
            ui_pages[page][1] = line2
            updated = True
        if updated:
            await show_ui_page(page)


async def show_ui_page(page):
    global ui_page
    if 0 <= page < len(ui_pages):
        await msgq.put((_MSG_LCD_LINE0, ui_pages[page][0]))  # update display
        await msgq.put((_MSG_LCD_LINE1, ui_pages[page][1]))  # update display
        ui_page = page


async def msg_loop(q):
    global antenna_bands, antenna_names, antenna_request_tries, band_antennae, broadcast_receiver_task, \
        current_antenna, current_antenna_list_index, current_antenna_name, current_band_number, \
        network_connected, radio_name, radio_power, receive_broadcasts, \
        switch_connected, switch_timeouts, udp_timeout_timer

    radio_1_antenna = -1
    radio_2_antenna = -1
    radio_names = None

    while True:
        msg = await q.get()
        t0 = milliseconds()
        m0 = msg[0]
        m1 = msg[1]
        # if logging.should_log(logging.DEBUG):
        #    logging.debug(f'msg received: {m0} : {m1}', 'main:msg_loop')
        try:
            if m0 == 0:
                logging.error(f'impossible message 0')
            elif m0 == _MSG_BTN_1:  # show radio status
                if m1 == 0:  # short press
                    await show_ui_page(_RADIO_DATA_PAGE)
            elif m0 == _MSG_BTN_2:  # show network status
                if m1 == 0:  # short press
                    await show_ui_page(_NETWORK_DATA_PAGE)
            elif m0 == _MSG_BTN_3:  # UP button
                if m1 == 0:  # short press
                    if ui_page == _RADIO_DATA_PAGE:
                        # next antenna for this band.
                        await change_band_antenna(up=True)
            elif m0 == _MSG_BTN_4:  # DOWN button
                if m1 == 0:  # short press
                    if ui_page == _RADIO_DATA_PAGE:
                        # previous antenna for this band.
                        await change_band_antenna(up=False)
            elif m0 == _MSG_POWER_SENSE:  # power sense changed
                if m1 == 0:
                    # detect missing radio.  do something about it.
                    radio_power = True
                    logging.info('radio power is on', 'main:msg_loop')
                    band_detector.invalidate()
                else:
                    radio_power = False
                    logging.info('radio power is off', 'main:msg_loop')
                    await update_ui_page(_RADIO_DATA_PAGE, b'%s No Power' % radio_name, None)
            elif m0 == _MSG_NETWORK_UPDOWN:
                # network up/down
                if logging.should_log(logging.DEBUG):
                    logging.debug(f'msg received: {msg}', 'main:msg_loop:MSG_NETWORK_UPDOWN')
                if m1 == 1:  # network is up!
                    logging.info('Network is up!', 'main:msg_loop:_MSG_NETWORK_UPDOWN')
                    network_connected = True
                    if udp_timeout_timer < 0:
                        udp_timeout_timer = timer_mgr.add_timer(delay=5.0,
                                                                callback=put_timer_message,
                                                                arg=(_MSG_UDP_TIMEOUT, (0, b'switch message timeout')),
                                                                auto_reset=True)
                    asyncio.create_task(set_rtc_time())  # set the clock
                else:
                    logging.warning('Network is DOWN!', 'main:msg_loop:_MSG_NETWORK_UPDOWN')
                    network_connected = False
                    if receive_broadcasts is not None:
                        receive_broadcasts.stop()
                        receive_broadcasts = None
                    if broadcast_receiver_task is not None:
                        broadcast_receiver_task.cancel()
                        broadcast_receiver_task = None
                    if udp_timeout_timer >= 0:
                        timer_mgr.cancel_timer(udp_timeout_timer)
                        udp_timeout_timer = -1
                    set_inhibit(1)
                    switch_connected = False
                    switch_timeouts = 0

            elif m0 == _MSG_LCD_LINE0:  # LCD line 1
                lcd[0] = m1
                if logging.should_log(logging.INFO):
                    # logging as bytes
                    logging.info(b'LCD0: "' + lcd[0] + b'"', 'main:msg_loop')
            elif m0 == _MSG_LCD_LINE1:  # LCD line 2
                lcd[1] = m1
                if logging.should_log(logging.INFO):
                    # logging as bytes
                    logging.info(b'LCD1: "' + lcd[1] + b'"', 'main:msg_loop')
            elif m0 == _MSG_BAND_CHANGE:  # band change detected
                if logging.should_log(logging.INFO):
                    logging.info(f'band change, power = {radio_power}, m1={m1}', 'main:msg_loop')
                if not radio_power:
                    await update_ui_page(_RADIO_DATA_PAGE, b'%s No Power' % radio_name, None)
                    set_inhibit(1)
                else:
                    if 0 <= m1 < len(ELECRAFT_BAND_MAP):
                        current_band_number = ELECRAFT_BAND_MAP[m1]
                        if len(antenna_names) > 0:  # only change bands if there are antennas.
                            await new_band(current_band_number)
                        else:  # no switch status yet -- we cannot know the antenna; keep TX inhibited
                            logging.warning('band changed but no switch status, keeping TX inhibited',
                                            'main:msg_loop:_MSG_BAND_CHANGE')
                            set_inhibit(1)
                            await update_ui_page(_RADIO_DATA_PAGE,
                                                 b'%s %s' % (radio_name, BANDS[current_band_number]), None)
                    else:
                        errmsg = b'unknown band # %d' % m1
                        logging.error(errmsg)
                        await update_ui_page(_RADIO_DATA_PAGE, errmsg, None)
                        set_inhibit(1)
            elif m0 == _MSG_ANTENNA_RESPONSE:  # http select antenna response
                http_status = m1[0]
                # 'replace' so a non-UTF-8 byte from the switch cannot raise and
                # kill msg_loop (the only consumer task).
                payload = m1[1].decode('utf-8', 'replace').strip()
                if http_status == _API_STATUS_TIMEOUT:
                    if current_antenna == requested_antenna and current_antenna >= 1:
                        # the UDP broadcast already shows the antenna we asked for -- the
                        # request likely succeeded but the response was slow.  do not inhibit.
                        logging.info(f'api timed out but udp broadcast already shows antenna '
                                     f'{requested_antenna} selected', 'main:msg_loop')
                        display_antenna_name = current_antenna_name
                        if len(band_antennae) > 1:
                            display_antenna_name = b'%s + %i' % (current_antenna_name,
                                                                 len(band_antennae) - 1)
                        await update_ui_page(_RADIO_DATA_PAGE, None, display_antenna_name)
                        set_inhibit(0)
                    elif requested_antenna >= 1 and antenna_request_tries < _MAX_ANTENNA_REQUEST_RETRIES:
                        # the switch has not confirmed the requested antenna; retry the call.
                        antenna_request_tries += 1
                        logging.warning(f'api timed out, antenna not confirmed by udp broadcast, '
                                        f'retry {antenna_request_tries}/{_MAX_ANTENNA_REQUEST_RETRIES}',
                                        'main:msg_loop')
                        await update_ui_page(_RADIO_DATA_PAGE, None, b'Requesting Antenna')
                        set_inhibit(1)
                        await call_select_antenna_api(requested_antenna, (_MSG_ANTENNA_RESPONSE, (0, '')), msgq)
                    else:
                        # retries exhausted.  the periodic UDP status broadcast remains the
                        # authority on whether the switch is alive, so switch_connected is left alone.
                        current_antenna = -1
                        current_antenna_name = b'_Switch API Timeout_'
                        #                       '12345678901234567890'
                        await update_ui_page(_RADIO_DATA_PAGE, None, current_antenna_name)
                        set_inhibit(1)
                elif http_status == _API_STATUS_ERROR or http_status == _API_STATUS_READ_ERROR:
                    switch_connected = False
                    current_antenna = -1
                    current_antenna_name = b'__Switch API Error__'
                    #                       '12345678901234567890'
                    await update_ui_page(_RADIO_DATA_PAGE, None, current_antenna_name)
                    set_inhibit(1)
                elif http_status == HTTP_STATUS_OK:
                    logging.debug('antenna request was successful', 'main:msg_loop')
                    antenna_request_tries = 0  # the request demonstrably worked; fresh budget
                    if receive_broadcasts is not None:
                        receive_broadcasts.invalidate()

                elif HTTP_STATUS_BAD_REQUEST <= http_status <= 499:
                    if len(band_antennae) == 0 or current_antenna_list_index == len(band_antennae) - 1:
                        logging.warning(b'no antenna available for band %s' % payload, 'main:msg_loop')
                        await update_ui_page(_RADIO_DATA_PAGE, None, b'*%s*' % payload)
                        set_inhibit(1)
                    else:
                        # if there is another antenna candidate, try to get it
                        logging.info(f'API call returned HTTP status {http_status} {m1}',
                                     'main:msg_loop:MSG_ANTENNA_RESPONSE')
                        await update_ui_page(_RADIO_DATA_PAGE, None, b'')
                        if current_antenna_list_index < len(band_antennae) - 1:
                            current_antenna_list_index = current_antenna_list_index + 1
                        antenna_request_tries = 0  # fresh budget for the next candidate antenna
                        await call_select_antenna_api(band_antennae[current_antenna_list_index] + 1,
                                                      (_MSG_ANTENNA_RESPONSE, (0, '')), msgq)
                else:  # some other HTTP/status code...
                    logging.warning(f'select antenna API call returned status {http_status} {m1}', 'main:msg_loop')
            elif m0 == _MSG_DATAGRAM_RECEIVED:
                # logging.debug(f'udp message {m1}', 'main:msg_loop:_MSG_UDP_RESPONSE')
                if m1 is None:
                    # alive heartbeat, nothing changed
                    switch_timeouts = 0
                    if not switch_connected:
                        logging.info('switch_connected False to True transition',
                                     'main:msg_loop:_MSG_UDP_RESPONSE')
                    switch_connected = True
                    if udp_timeout_timer >= 0:
                        timer_mgr.reset_timer(udp_timeout_timer)
                elif len(m1) == MSG_PAYLOAD_LENGTH:
                    switch_timeouts = 0
                    if not switch_connected:
                        logging.info('switch_connected False to True transition',
                                     'main:msg_loop:_MSG_UDP_RESPONSE')
                    switch_connected = True

                    # reset switch message timer.
                    if udp_timeout_timer >= 0:
                        timer_mgr.reset_timer(udp_timeout_timer)

                    if len(m1[MSG_PAYLOAD_ANTENNAS_SELECTED]) == NUM_RADIOS:
                        payload_antennas_selected = m1[MSG_PAYLOAD_ANTENNAS_SELECTED]
                        radio_1_antenna = payload_antennas_selected[0]
                        radio_2_antenna = payload_antennas_selected[1]

                    if len(m1[MSG_PAYLOAD_RADIO_NAMES]) == NUM_RADIOS:
                        radio_names = m1[MSG_PAYLOAD_RADIO_NAMES]
                    if len(m1[MSG_PAYLOAD_ANTENNA_NAMES]) == NUM_ANTENNAS:
                        antenna_names = m1[MSG_PAYLOAD_ANTENNA_NAMES]
                    if len(m1[MSG_PAYLOAD_ANTENNA_BANDS]) == NUM_ANTENNAS:
                        antenna_bands = m1[MSG_PAYLOAD_ANTENNA_BANDS]

                    # if logging.should_log(logging.DEBUG):
                    #    logging.debug(f'radio_1_antenna: {radio_1_antenna} radio_2_antenna:{radio_2_antenna}' 'main:msg_loop:_MSG_UDP_RESPONSE')
                    #    logging.debug(f'radio_names: {radio_names}' 'main:msg_loop:_MSG_UDP_RESPONSE')
                    #    logging.debug(f'antenna_names: {antenna_names}', 'main:msg_loop:_MSG_UDP_RESPONSE')
                    #    logging.debug(f'antenna_bands: {antenna_bands}', 'main:msg_loop:_MSG_UDP_RESPONSE')

                    if (radio_number == 1 or radio_number == 2) and radio_names is not None:
                        radio_name = radio_names[radio_number - 1]
                    else:
                        radio_name = b'unknown radio %i' % radio_number
                    current_antenna = -1
                    if radio_number == 1:
                        current_antenna = radio_1_antenna
                    elif radio_number == 2:
                        current_antenna = radio_2_antenna
                    if current_antenna == 0:
                        current_antenna_name = b'Antenna DISCONNECTED'
                    elif 1 <= current_antenna <= 8:
                        current_antenna_name = antenna_names[current_antenna - 1]
                    else:
                        current_antenna_name = b'unknown antenna %i' % current_antenna
                    if len(band_antennae) > 1:
                        display_antenna_name = b'%s + %i' % (current_antenna_name, len(band_antennae) - 1)
                    else:
                        display_antenna_name = current_antenna_name

                    await update_ui_page(_RADIO_DATA_PAGE, None, display_antenna_name)

                    if not radio_power:
                        errmsg = b'%s No Power' % radio_name
                        if logging.should_log(logging.DEBUG):  # doesn't matter
                            logging.debug(errmsg, 'main:msg_loop:NoPower')
                        await update_ui_page(_RADIO_DATA_PAGE, errmsg, None)
                        set_inhibit(1)
                    else:
                        if current_band_number < 1 or current_band_number > 13:
                            # this does not look like a valid band choice, read the band data again.
                            band_detector.invalidate()
                        else:
                            await update_ui_page(_RADIO_DATA_PAGE, b'%s %s' % (radio_name, BANDS[current_band_number]),
                                                 None)
                            if current_antenna < 1 or current_antenna > len(antenna_bands):
                                # antenna index out of range -- corrupt datagram? keep TX inhibited.
                                logging.warning(f'invalid antenna index {current_antenna} in udp response',
                                                'main:msg_loop:_MSG_UDP_RESPONSE')
                                set_inhibit(1)
                            else:
                                antenna_mask = antenna_bands[current_antenna - 1]
                                if antenna_mask < 0 or antenna_mask > 0x1FFF:
                                    # band mask out of range -- corrupt datagram? keep TX inhibited.
                                    logging.warning(f'invalid antenna band mask {antenna_mask} in udp response',
                                                    'main:msg_loop:_MSG_UDP_RESPONSE')
                                    set_inhibit(1)
                                elif (MASKS[current_band_number] & antenna_mask) or \
                                        current_antenna == requested_antenna:
                                    # the switch reports the antenna we asked for -- confirmation
                                    # that the request was received and applied.
                                    set_inhibit(0)
                                    # the antenna name line was already refreshed above with this same value
                                else:
                                    set_inhibit(1)
                                    # try to get the right band...
                                    await new_band(current_band_number)
                else:
                    logging.error(f'udp message is wrong length: {len(m1)}, expected {MSG_PAYLOAD_LENGTH}.',
                                  'main:msg_loop:_MSG_UDP_RESPONSE')
            elif m0 == _MSG_UDP_TIMEOUT:
                switch_timeouts += 1
                if logging.should_log(logging.DEBUG):
                    logging.debug(f'switch timeouts={switch_timeouts}', 'main:msg_loop:_MSG_UDP_TIMEOUT')
                if switch_timeouts > 0 and switch_connected:
                    logging.warning('switch_connected True to False transition',
                                    'main:msg_loop:_MSG_UDP_TIMEOUT:')
                    set_inhibit(1)
                    switch_connected = False
                    if receive_broadcasts is not None:
                        receive_broadcasts.invalidate()
                    current_antenna = -1
                    current_antenna_name = b'No Antenna Switch!'
                    display_antenna_name = current_antenna_name
                    await update_ui_page(_RADIO_DATA_PAGE, None, display_antenna_name)
            else:
                logging.error(f'unhandled message ({m0}, {m1})', 'main:msg_loop')
        except Exception as e:
            # A handler bug must not kill msg_loop (the only consumer task);
            # log it and keep processing.  CancelledError is a BaseException
            # on MicroPython, so cancellation still propagates correctly.
            logging.exception(f'exception handling message {m0}: {e}', 'main:msg_loop', e)
        dt = elapsed_ms(t0)
        if dt > 100:
            logging.warning(f'Message {m0} handling took {dt} ms.', 'main:msg_loop')
        # elif logging.should_log(logging.DEBUG):
        #     logging.debug(f'Message {m0} handling took {dt} ms.', 'main:msg_loop')


async def net_msg_func(message: bytes | str, msg_status=0) -> None:
    if logging.should_log(logging.DEBUG):
        logging.debug(f'network message: "{message.strip()}", {msg_status}', 'main:net_msg_func')
    if isinstance(message, str):
        logging.warning(f'*** message is str, converting "{message}"', 'main:net_msg_func')
        message = message.strip().encode()
    lines = message.split(b'\n')
    if len(lines) == 1:
        await update_ui_page(_NETWORK_DATA_PAGE, message)
    else:
        await update_ui_page(_NETWORK_DATA_PAGE, lines[0], lines[1])
    if msg_status == 1:
        await msgq.put((_MSG_NETWORK_UPDOWN, 1))
    elif msg_status == -1:
        await msgq.put((_MSG_NETWORK_UPDOWN, 0))


async def put_timer_message(msg):
    if logging.should_log(logging.DEBUG):
        logging.debug(f'put timer message: {msg}')
    await msgq.put(msg)


async def main():
    global broadcast_receiver_task, config, keep_running, picow_network, radio_number, receive_broadcasts, switch_host, switch_name
    config_level = config.get('log_level')
    if config_level:
        logging.set_level(config_level)

    set_inhibit(1)

    radio_number = config.get('radio_number', -1)
    auto_on = config.get('auto_on', False)
    switch_host = config.get('switch_ip', 'ant-switch.local').encode()
    switch_name = config.get_bytes('switch_name', 'ant-switch')
    ap_mode = sw1.value() == 0

    web_port = safe_int(config.get('web_port') or DEFAULT_WEB_PORT, DEFAULT_WEB_PORT)
    if web_port < 1 or web_port > 65535:
        web_port = DEFAULT_WEB_PORT

    if upython:
        gc.threshold(2048)
        picow_network = PicowNetwork(config, DEFAULT_SSID, DEFAULT_SECRET, net_msg_func,
                                     access_point_mode=ap_mode, long_messages=True)
        _msg_loop_task = asyncio.create_task(msg_loop(msgq))
        if logging.get_level() != logging.DEBUG:
            try:
                _ = Watchdog()
            except NameError:
                pass
    else:
        picow_network = None
        _msg_loop_task = None

    logging.info(f'Starting web service on port {web_port}', 'main:main')
    _web_server_task = asyncio.create_task(asyncio.start_server(http_server.serve_http_client, '0.0.0.0', web_port))

    auto_power_timer = 5 if auto_on else 0
    ten_count = 0
    ip_address = None
    sleep_ms = asyncio.sleep_ms
    while keep_running:
        await sleep_ms(100)
        if ten_count == 5:  # do this on the opposite side of the minute from the normal 1-second tasks
            pre_alloc = gc.mem_alloc()
            gc.collect()
            free = gc.mem_free()
            alloc = gc.mem_alloc()
            if logging.should_log(logging.DEBUG):
                logging.debug(f'Memory: {alloc} allocated, {free} free '
                              f'({free / (free + alloc) * 100:6.2f}% free, reclaimed={pre_alloc - alloc})')
        ten_count += 1
        if ten_count == 10:
            ten_count = 0
            if picow_network is not None:
                ip_address = picow_network.get_ip_address()

            if ip_address is not None:
                if receive_broadcasts is None:
                    netmask = picow_network.get_netmask()
                    broadcast_address = calculate_broadcast_address(ip_address, netmask)
                    receive_broadcasts = ReceiveBroadcasts(receive_ip=broadcast_address,
                                                           receive_port=65073,
                                                           message_queue=msgq,
                                                           message_id=_MSG_DATAGRAM_RECEIVED,
                                                           switch_name=switch_name)
                    if not receive_broadcasts.run:
                        # bind failed inside __init__; drop the object so the next
                        # pass retries (otherwise no status broadcasts until a
                        # network down/up cycle).
                        receive_broadcasts = None
                    else:
                        broadcast_receiver_task = asyncio.create_task(receive_broadcasts.wait_for_datagram())

            if auto_power_timer > 0:
                auto_power_timer -= 1
                if auto_power_timer == 0:
                    if not radio_power:
                        logging.info('Attempting to auto-power-on the radio...', 'main:main')
                        await power_on()
        diag_led.toggle()

    config.flush()

    if upython:
        logging.warning('calling soft_reset', 'main:main')
        machine.soft_reset()


if __name__ == '__main__':
    reset_cause = machine.reset_cause()
    logging.set_level(logging.INFO)
    logging.info(f'starting, reset_cause={reset_cause}', 'main:__main__')
    logging.info(f'BandSelector version {__version__} running on {sys.implementation[2]}', 'main:__main__')
    machine_info = os.uname().machine

    if "RP2350" in machine_info:
        machine.freq(200000000)  # overclock to 200 Mhz, is now supported, stock pico 2 is 150 MHz, pico is 133 MHz.
        logging.info(f'clock set to {machine.freq()} hz')
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info('KeyboardInterrupt -- bye bye', 'main:__main__')
    finally:
        logging.info('finally', 'main:__main__')
        # de-init the network
        if picow_network is not None:
            picow_network.deinit()
    config.flush()
    logging.info('done', 'main:__main__')
