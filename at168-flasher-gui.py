#!/usr/bin/env python3

# Copyright 2025 Dual Tachyon
# https://github.com/DualTachyon
#
# DearPyGui interface by Joel Calado
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
#     Unless required by applicable law or agreed to in writing, software
#     distributed under the License is distributed on an "AS IS" BASIS,
#     WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#     See the License for the specific language governing permissions and
#     limitations under the License.

import os
import re
import threading
import time
import zipfile
from struct import pack, unpack

import dearpygui.dearpygui as dpg
import serial
import serial.tools.list_ports

# Keep in sync with the release tag and the title in docs/index.html.
VERSION = '1.0.0'

# ----------------------------------------------------------------------------
# Flashing protocol (UPDATE / WRITE)
# ----------------------------------------------------------------------------
BASE_ADDRESS = 0x08004000
BAUDRATE = 4000000
CHUNK = 32

# Firmware size sanity bounds. The image is written into the STM32 flash
# starting at BASE_ADDRESS, so anything tiny is almost certainly the wrong
# file and anything huge won't fit the expected region.
FW_MIN_SIZE = 16 * 1024          # 16 KiB
FW_MAX_SIZE = 4 * 1024 * 1024    # 4 MiB

# Official (and packaged) firmware ships as three files sharing a stem:
#   .CDD  concatenated segment data
#   .CDI  one 278-byte record per segment: a 256-byte space-padded name,
#         then <IIIIIH> flash address, size, offset into the CDD, and three
#         fields we don't need. Official images usually have 2 segments.
#   .spi  header with the CDD length and the target model string.
# Flashing a multi-segment CDD as one raw image puts every segment after the
# first at the wrong address, so the CDI is mandatory for a CDD.
CDI_RECORD_SIZE = 278
CDI_NAME_SIZE = 256
SPI_MODEL_OFFSET = 14
EXPECTED_MODEL = b'D168UV'

# ----------------------------------------------------------------------------
# Calibration backup protocol (PROGRAM / READ)
# ----------------------------------------------------------------------------
CALIB_BAUD = 921600
CALIB_TIMEOUT = 3.0
READ_CHUNK = 128
EXPECTED_DEVICE_ID = b"ID168UV\x00V100\x00\x00\x06"
READ_REGIONS = [
    (0x02F60000, 2048, 'calibration'),
    (0x02FA0000,  512, 'device-info'),
]

# ----------------------------------------------------------------------------
# Calibration restore protocol (PROGRAM in update mode / WRITE)
#
# Writes the READ_REGIONS blobs back. The radio must be in update mode (hold
# PTT+PF2 while powering on); in normal mode PROGRAM answers 'QX\x06' instead
# of a bare ACK. Each region is padded with 0xFF to the bootloader's flush
# unit, and its flash bank is then marked valid with a marker packet.
# ----------------------------------------------------------------------------
RESTORE_BAUD = 921600
RESTORE_TIMEOUT = 5.0
RESTORE_RETRIES = 3              # per packet, on a checksum NAK
RESTORE_FLUSH_UNIT = 1024
RESTORE_BLOCK_MASK = 0xFFFE0000
RESTORE_MARKER_OFFSET = 0x1FFE0
RESTORE_MARKER = b'\xFF' * (CHUNK - 4) + b'\x55\x55\xAA\xAA'

# ----------------------------------------------------------------------------
# License install protocol (PROGRAM / WRITE)
# ----------------------------------------------------------------------------
LICENSE_BAUD = 4000000
LICENSE_SIZE = 96               # license blobs are exactly 96 bytes
LICENSE_ADDRESS = 0x2EC0000
LICENSE_CHUNK = 16


class _Cancelled(Exception):
    """Raised inside the backup worker when the user cancels."""


# ----------------------------------------------------------------------------
# Shared state between the UI and the worker threads.
# ----------------------------------------------------------------------------
state = {
    'firmware_path': None,
    'firmware': None,
    'license_path': None,
    'license': None,
    'restore': {},        # region name -> (path, data), see READ_REGIONS
    'confirm_action': None,
    'busy': False,        # any long operation is running (locks shared controls)
    'flashing': False,    # flash loop active    (also the cancel flag)
    'backuping': False,   # backup loop active   (also the cancel flag)
    'licensing': False,   # license loop active  (also the cancel flag)
    'restoring': False,   # restore loop active  (cannot be cancelled)
    'calib_dir': os.getcwd(),
    'worker': None,
}

# Maps a serial device path to its human-readable description.
port_info = {}


def log(msg, level='info'):
    """Append a timestamped line to the log window (thread-safe enough for dpg)."""
    colors = {
        'info': (220, 220, 220),
        'ok': (120, 220, 120),
        'warn': (230, 200, 90),
        'error': (240, 110, 110),
    }
    stamp = time.strftime('%H:%M:%S')
    dpg.add_text(f'[{stamp}] {msg}', color=colors.get(level, colors['info']),
                 parent='log_window', wrap=0)
    # Auto-scroll to the bottom.
    dpg.set_y_scroll('log_window', -1.0)


# ----------------------------------------------------------------------------
# Serial port discovery
# ----------------------------------------------------------------------------
def list_ports():
    """Return the candidate serial ports, preferring real USB serial devices.

    On Linux, comports() also reports the phantom /dev/ttyS0..31 legacy UARTs
    that the kernel always enumerates whether or not anything is attached. USB
    serial adapters expose a USB VID, so we prefer those; otherwise we still
    drop the legacy /dev/ttyS* noise so an empty list means "nothing plugged in".
    """
    ports = serial.tools.list_ports.comports()
    usb = [p for p in ports if p.vid is not None]
    if usb:
        return usb
    return [p for p in ports if not re.match(r'/dev/ttyS\d+$', p.device)]


def refresh_ports(sender=None, app_data=None, quiet=False):
    global port_info
    ports = list_ports()
    port_info = {p.device: (p.description or 'Unknown device') for p in ports}
    devices = list(port_info.keys())

    if devices:
        dpg.configure_item('port_combo', items=devices)
        current = dpg.get_value('port_combo')
        if current not in devices:
            dpg.set_value('port_combo', devices[0])
        update_port_desc()
        if not quiet:
            log(f'Found {len(devices)} serial port(s).')
    else:
        dpg.configure_item('port_combo', items=[])
        dpg.set_value('port_combo', '')
        dpg.set_value('port_desc_label', '')
        log('No serial ports found.', 'warn')
    update_controls()


def update_port_desc(sender=None, app_data=None):
    dev = dpg.get_value('port_combo')
    desc = port_info.get(dev, '')
    dpg.set_value('port_desc_label', desc)
    update_controls()


# ----------------------------------------------------------------------------
# Control enable/disable (shared lock)
# ----------------------------------------------------------------------------
def update_controls():
    """Reflect the current busy/readiness state onto every interactive item."""
    busy = state['busy']
    port_ok = bool(dpg.get_value('port_combo'))

    # Shared controls
    dpg.configure_item('refresh_button', enabled=not busy)
    dpg.configure_item('port_combo', enabled=not busy)

    # Flash tab
    dpg.configure_item('browse_button', enabled=not busy)
    dpg.configure_item('flash_button', enabled=(
        not busy and state['firmware'] is not None and port_ok))

    # Backup tab
    dpg.configure_item('calib_folder_button', enabled=not busy)
    dpg.configure_item('calib_button', enabled=(not busy and port_ok))

    # Restore tab
    for _, _, name in READ_REGIONS:
        dpg.configure_item(f'restore_browse_{name}', enabled=not busy)
    dpg.configure_item('restore_button', enabled=(
        not busy and port_ok and len(state['restore']) == len(READ_REGIONS)))

    # License tab
    dpg.configure_item('license_browse_button', enabled=not busy)
    dpg.configure_item('license_button', enabled=(
        not busy and state['license'] is not None and port_ok))


def show_file_dialog(tag):
    """Open one of the internal file dialogs, sized to fit the current window.

    DearPyGui file dialogs are drawn *inside* the viewport rather than as a
    native OS dialog, so a fixed size can overflow the app window - notably on
    high-DPI displays (e.g. 200-250% scaling), where the dialog's own controls
    (the OK/Cancel buttons, path bar) end up clipped and unreachable. Fit the
    dialog to the live viewport client area every time it opens so it works at
    any scale and after the user resizes the window.
    """
    vw = dpg.get_viewport_client_width()
    vh = dpg.get_viewport_client_height()
    dpg.configure_item(tag, width=max(320, int(vw * 0.92)),
                       height=max(240, int(vh * 0.85)))
    dpg.show_item(tag)


# ----------------------------------------------------------------------------
# Firmware selection
# ----------------------------------------------------------------------------
def check_firmware(size):
    """Return a list of (message, level) sanity warnings for the firmware."""
    warnings = []
    if size == 0:
        warnings.append(('Firmware file is empty - cannot flash.', 'error'))
    elif size < FW_MIN_SIZE:
        warnings.append(
            (f'Firmware is only {size} bytes - is this the right file?', 'warn'))
    if size > FW_MAX_SIZE:
        warnings.append(
            (f'Firmware is {size} bytes - larger than expected, check the file.',
             'warn'))
    return warnings


def find_sibling(path, ext):
    """Find a file next to `path` with the same stem and extension `ext`,
    ignoring case (packages mix .CDD/.CDI with a lowercase .spi)."""
    folder = os.path.dirname(path) or '.'
    want = (os.path.splitext(os.path.basename(path))[0] + ext).lower()
    for name in os.listdir(folder):
        if name.lower() == want:
            return os.path.join(folder, name)
    return None


def parse_cdi(cdi, cdd):
    """Split a CDD into [(address, data, name)] using its CDI records.

    Raises ValueError for anything that doesn't look safe to flash."""
    if not cdi or len(cdi) % CDI_RECORD_SIZE:
        raise ValueError(f'CDI is {len(cdi)} bytes, expected a multiple of '
                         f'{CDI_RECORD_SIZE}.')
    segments = []
    for i in range(0, len(cdi), CDI_RECORD_SIZE):
        rec = cdi[i:i + CDI_RECORD_SIZE]
        name = rec[:CDI_NAME_SIZE].split(b'\x00')[0].decode('ascii', 'replace').strip()
        addr, size, offset, _, _, _ = unpack('<IIIIIH', rec[CDI_NAME_SIZE:])
        if size == 0:
            raise ValueError(f'Segment "{name}" is empty.')
        if offset + size > len(cdd):
            raise ValueError(f'Segment "{name}" runs past the end of the CDD '
                             f'(offset 0x{offset:X} + size 0x{size:X} > '
                             f'0x{len(cdd):X}).')
        if addr < BASE_ADDRESS:
            raise ValueError(f'Segment "{name}" targets 0x{addr:08X}, below '
                             f'0x{BASE_ADDRESS:08X} (bootloader).')
        segments.append((addr, cdd[offset:offset + size], name))

    # Segments are written padded to CHUNK, so check overlap on padded ends.
    ordered = sorted(segments, key=lambda seg: seg[0])
    for (a1, d1, n1), (a2, _, n2) in zip(ordered, ordered[1:]):
        if a1 + -(-len(d1) // CHUNK) * CHUNK > a2:
            raise ValueError(f'Segments "{n1}" and "{n2}" overlap.')
    return segments


def check_spi(spi, cdd_size):
    """Return (message, level) warnings from the package's .spi header."""
    if len(spi) < SPI_MODEL_OFFSET + len(EXPECTED_MODEL):
        return [(f'SPI file is only {len(spi)} bytes - ignoring it.', 'warn')]
    warnings = []
    model = spi[SPI_MODEL_OFFSET:SPI_MODEL_OFFSET + 12].decode('ascii', 'replace').strip()
    if not spi[SPI_MODEL_OFFSET:].startswith(EXPECTED_MODEL):
        warnings.append((f'Firmware is for model "{model}", not '
                         f'{EXPECTED_MODEL.decode()} - refusing to flash.', 'error'))
    spi_size = unpack('<I', spi[6:10])[0]
    if spi_size != cdd_size:
        warnings.append((f'SPI says the CDD is {spi_size} bytes but it is '
                         f'{cdd_size} - package may be corrupt.', 'warn'))
    return warnings


def read_package_files(path):
    """Collect a package's files as {ext: data} from a .zip or from the
    files next to `path`."""
    if os.path.splitext(path)[1].lower() == '.zip':
        files = {}
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                ext = os.path.splitext(info.filename)[1].lower()
                if ext not in ('.cdd', '.cdi', '.spi'):
                    continue
                if ext in files:
                    raise ValueError(f'Zip holds more than one {ext} file.')
                files[ext] = z.read(info)
        return files

    files = {}
    for ext in ('.cdd', '.cdi', '.spi'):
        sibling = find_sibling(path, ext)
        if sibling:
            with open(sibling, 'rb') as f:
                files[ext] = f.read()
    return files


def load_firmware(path):
    """Load a raw .bin or a CDD/CDI/spi package (loose files or a .zip).

    Returns (segments, warnings) where segments is [(address, data, name)]."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in ('.cdd', '.cdi', '.spi', '.zip'):
        with open(path, 'rb') as f:
            data = f.read()
        return [(BASE_ADDRESS, data, os.path.basename(path))], check_firmware(len(data))

    files = read_package_files(path)
    cdd, cdi = files.get('.cdd'), files.get('.cdi')
    if cdd is None or cdi is None:
        missing = ' and '.join(e for e, d in (('.CDD', cdd), ('.CDI', cdi))
                               if d is None)
        where = ('in the zip' if ext == '.zip'
                 else '(must sit next to it with the same name)')
        raise ValueError(f'Firmware package is missing its {missing} file {where}.')

    warnings = check_firmware(len(cdd))
    if '.spi' in files:
        warnings += check_spi(files['.spi'], len(cdd))
    else:
        warnings.append(('No .spi file found - cannot verify the target model.',
                         'warn'))

    segments = parse_cdi(cdi, cdd)
    used = sum(len(d) for _, d, _ in segments)
    if used != len(cdd):
        warnings.append((f'CDI segments cover {used} of {len(cdd)} CDD bytes.',
                         'warn'))
    return segments, warnings


def firmware_size(segments):
    return sum(len(d) for _, d, _ in segments)


def on_firmware_selected(sender, app_data):
    # app_data['file_path_name'] usually holds the chosen file, but depending
    # on how the dialog is dismissed (double-click vs. OK) it can come back as
    # just the directory. Fall back to the 'selections' map, which holds the
    # actual highlighted file(s) as {name: full_path}.
    path = app_data.get('file_path_name')
    if not path or not os.path.isfile(path):
        selections = app_data.get('selections') or {}
        path = next(iter(selections.values()), None)
    if not path or not os.path.isfile(path):
        log('Could not determine the selected firmware file.', 'warn')
        return
    try:
        segments, warnings = load_firmware(path)
    except Exception as e:
        warnings = [(f'Error loading firmware: {e}', 'error')]
        segments = None

    for msg, level in warnings:
        log(msg, level)

    # Errors (empty file, bad CDI, wrong model) make the file unusable;
    # refuse to arm the flash button for it.
    if segments is None or any(level == 'error' for _, level in warnings):
        state['firmware_path'] = None
        state['firmware'] = None
        dpg.set_value('firmware_label', '(invalid file)')
        update_controls()
        return

    size = firmware_size(segments)
    state['firmware_path'] = path
    state['firmware'] = segments
    name = os.path.basename(path)
    if len(segments) > 1:
        name = os.path.splitext(name)[0]
    count = f', {len(segments)} segments' if len(segments) > 1 else ''
    dpg.set_value('firmware_label', f'{name}  ({size} bytes{count})')
    if len(segments) > 1:
        for addr, data, seg_name in segments:
            log(f'  {seg_name}: 0x{addr:08X}, {len(data)} bytes')
    if not warnings:
        log(f'Loaded firmware "{name}" ({size} bytes{count}).', 'ok')
    update_controls()


# ----------------------------------------------------------------------------
# License selection
# ----------------------------------------------------------------------------
def on_license_selected(sender, app_data):
    # See on_firmware_selected for why we fall back to the 'selections' map.
    path = app_data.get('file_path_name')
    if not path or not os.path.isfile(path):
        selections = app_data.get('selections') or {}
        path = next(iter(selections.values()), None)
    if not path or not os.path.isfile(path):
        log('Could not determine the selected license file.', 'warn')
        return
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except Exception as e:
        log(f'Error loading license: {e}', 'error')
        return

    if len(data) != LICENSE_SIZE:
        log(f'Invalid license file: {len(data)} bytes '
            f'(expected {LICENSE_SIZE}).', 'error')
        state['license_path'] = None
        state['license'] = None
        dpg.set_value('license_label', '(invalid file)')
        update_controls()
        return

    state['license_path'] = path
    state['license'] = data
    dpg.set_value('license_label', f'{os.path.basename(path)}  ({len(data)} bytes)')
    log(f'Loaded license "{os.path.basename(path)}" ({len(data)} bytes).', 'ok')
    update_controls()


# ----------------------------------------------------------------------------
# Calibration restore selection
# ----------------------------------------------------------------------------
def load_restore_file(region, path):
    """Validate `path` as the backup of `region` and arm it for restore."""
    size = next(s for _, s, n in READ_REGIONS if n == region)
    error = None
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except Exception as e:
        error = f'Error loading {region} file: {e}'
    else:
        if len(data) != size:
            error = (f'Invalid {region} file: {len(data)} bytes '
                     f'(expected exactly {size}).')
        elif len(set(data)) == 1:
            # An erased or zeroed dump would wipe the radio's real values.
            error = (f'Invalid {region} file: every byte is '
                     f'0x{data[0]:02X} - this is not a real backup.')

    if error:
        log(error, 'error')
        state['restore'].pop(region, None)
        dpg.set_value(f'restore_label_{region}', '(invalid file)')
        return False

    state['restore'][region] = (path, data)
    name = os.path.basename(path)
    dpg.set_value(f'restore_label_{region}', f'{name}  ({len(data)} bytes)')
    log(f'Loaded {region} "{name}" ({len(data)} bytes).', 'ok')
    return True


def on_restore_selected(sender, app_data, user_data):
    """user_data is the region name the dialog was opened for."""
    region = user_data
    # See on_firmware_selected for why we fall back to the 'selections' map.
    path = app_data.get('file_path_name')
    if not path or not os.path.isfile(path):
        selections = app_data.get('selections') or {}
        path = next(iter(selections.values()), None)
    if not path or not os.path.isfile(path):
        log(f'Could not determine the selected {region} file.', 'warn')
        return

    # Backups are written as <prefix>-<region>.bin, so picking one of a pair
    # fills in any other region that is still empty from the same folder.
    suffix = f'-{region}.bin'
    if load_restore_file(region, path) and path.endswith(suffix):
        for _, _, other in READ_REGIONS:
            sibling = f'{path[:-len(suffix)]}-{other}.bin'
            if other not in state['restore'] and os.path.isfile(sibling):
                load_restore_file(other, sibling)
    update_controls()


# ----------------------------------------------------------------------------
# Flashing worker
# ----------------------------------------------------------------------------
def fmt_eta(seconds):
    seconds = int(seconds)
    if seconds >= 60:
        return f'{seconds // 60}m{seconds % 60:02d}s'
    return f'{seconds}s'


def flash_worker(port, segments):
    try:
        try:
            s = serial.Serial(port=port, baudrate=BAUDRATE, timeout=1)
        except Exception as e:
            log(f'Error opening serial port {port}: {e}', 'error')
            return

        log('Entering update mode...')
        s.write(b'UPDATE')
        if s.read() != b'\x06':
            log('Failed to start update mode!', 'error')
            s.close()
            return
        log('Update mode acknowledged.', 'ok')

        # Pad each segment to a multiple of the chunk size.
        padded = []
        for addr, data, name in segments:
            if len(data) % CHUNK > 0:
                data += b'\x00' * (CHUNK - (len(data) % CHUNK))
            padded.append((addr, data, name))

        total = firmware_size(padded)
        done = 0
        start = time.time()
        last_ui = 0.0
        for addr, firmware, name in padded:
            if len(padded) > 1:
                log(f'Writing {name} at 0x{addr:08X} ({len(firmware)} bytes)...')
            offset = 0
            while offset != len(firmware):
                if not state['flashing']:
                    log('Flashing cancelled by user.', 'warn')
                    s.close()
                    return

                body = pack('<I', addr + offset) + firmware[offset:offset + CHUNK]
                checksum = sum(body)
                packet = b'\x01' + body + pack('<H', checksum) + b'\x06'
                s.write(packet)
                if s.read() != b'\x06':
                    log(f'Failed to update at {addr + offset:08X}!', 'error')
                    s.close()
                    return

                offset += CHUNK
                done += CHUNK

                # Throttle UI updates so we don't spend the flash redrawing.
                now = time.time()
                if now - last_ui >= 0.1 or done == total:
                    last_ui = now
                    frac = done / total
                    elapsed = now - start
                    rate = done / elapsed if elapsed > 0 else 0          # bytes/s
                    eta = (total - done) / rate if rate > 0 else 0       # seconds
                    dpg.set_value('progress_bar', frac)
                    dpg.configure_item('progress_bar',
                                       overlay=f'{frac * 100:0.1f}%  ({done}/{total})')
                    dpg.set_value(
                        'addr_label',
                        f'0x{addr + offset:08X}   '
                        f'{rate / 1024:0.1f} KB/s   ETA {fmt_eta(eta)}')

        # Leave update mode.
        s.write(b'\x18')
        s.close()

        elapsed = time.time() - start
        dpg.configure_item('progress_bar', overlay='Complete')
        dpg.set_value('addr_label', '')
        log(f'Update complete! Wrote {total} bytes in {fmt_eta(elapsed)}.', 'ok')

    finally:
        state['flashing'] = False
        state['busy'] = False
        dpg.configure_item('flash_button', label='Flash Firmware')
        dpg.configure_item('cancel_button', enabled=False)
        update_controls()


# ----------------------------------------------------------------------------
# Calibration backup worker  (ported from at-calib.py)
# ----------------------------------------------------------------------------
def _calib_send(s, data):
    s.write(data)
    s.flush()


def _calib_recv(s, n):
    buf = b''
    deadline = time.monotonic() + CALIB_TIMEOUT
    while len(buf) < n:
        if not state['backuping']:
            raise _Cancelled()
        if time.monotonic() > deadline:
            raise TimeoutError(f'Timeout waiting for {n} bytes; got {len(buf)}')
        chunk = s.read(n - len(buf))
        if chunk:
            buf += chunk
            deadline = time.monotonic() + CALIB_TIMEOUT
    return buf


def _calib_checksum(data):
    return sum(data) & 0xFF


def _calib_read_block(s, addr, length):
    cmd = bytes([
        0x52,
        (addr >> 24) & 0xFF, (addr >> 16) & 0xFF,
        (addr >> 8) & 0xFF, addr & 0xFF,
        length & 0xFF,
    ])
    _calib_send(s, cmd)

    resp = _calib_recv(s, 8 + length)
    if resp[0] != 0x57:
        raise RuntimeError(f"Expected 'W' (0x57), got 0x{resp[0]:02X}")
    resp_addr = int.from_bytes(resp[1:5], 'big')
    resp_len = resp[5]
    if resp_addr != addr or resp_len != length:
        raise RuntimeError(
            f'Address/length mismatch: expected {addr:#010x}/{length}, '
            f'got {resp_addr:#010x}/{resp_len}')
    if resp[-1] != 0x06:
        raise RuntimeError('Missing ACK after data block')
    cksum = _calib_checksum(resp[1:-2])
    if cksum != resp[-2]:
        raise RuntimeError(
            f'Checksum mismatch at {addr:#010x}: '
            f'got 0x{cksum:02X}, expected 0x{resp[-2]:02X}')
    return resp[6:6 + length]


def backup_worker(port, out_dir, prefix):
    s = None
    try:
        try:
            s = serial.Serial(port=port, baudrate=CALIB_BAUD,
                              bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
                              stopbits=serial.STOPBITS_ONE, timeout=0.1)
        except Exception as e:
            log(f'Error opening serial port {port}: {e}', 'error')
            return

        log('Entering programming mode...')
        _calib_send(s, b'PROGRAM')
        if _calib_recv(s, 3) != bytes.fromhex('515806'):
            log('Failed to start programming mode!', 'error')
            return
        log('Programming mode acknowledged.', 'ok')

        # Verify we are talking to the expected radio before trusting any data.
        _calib_send(s, bytes([0x02]))
        idbuf = _calib_recv(s, 16)
        device_id = idbuf[:8] + idbuf[9:]
        if device_id != EXPECTED_DEVICE_ID:
            log(f'Device ID mismatch, aborting. Got {device_id!r}', 'error')
            return
        log('Device ID verified.', 'ok')

        total = sum(size for _, size, _ in READ_REGIONS)
        done = 0
        start = time.time()
        last_ui = 0.0
        regions = {}
        for base, size, name in READ_REGIONS:
            log(f'Reading {name} region 0x{base:08X} ({size} bytes)...')
            buf = bytearray()
            addr = base
            off = 0
            while off < size:
                if not state['backuping']:
                    raise _Cancelled()
                n = min(READ_CHUNK, size - off)
                buf += _calib_read_block(s, addr, n)
                off += n
                addr += n
                done += n

                now = time.time()
                if now - last_ui >= 0.1 or done == total:
                    last_ui = now
                    frac = done / total
                    dpg.set_value('calib_progress', frac)
                    dpg.configure_item('calib_progress',
                                       overlay=f'{frac * 100:0.1f}%')
                    dpg.set_value('calib_status', f'{name}: {off}/{size} bytes')
            regions[name] = bytes(buf)

        _calib_send(s, b'END')
        if _calib_recv(s, 1) != b'\x06':
            log('Unexpected response ending session.', 'warn')
        s.close()
        s = None

        # Write one file per region.
        safe_prefix = prefix.strip() or 'calibration'
        written = 0
        for _, _, name in READ_REGIONS:
            path = os.path.join(out_dir, f'{safe_prefix}-{name}.bin')
            with open(path, 'wb') as f:
                f.write(regions[name])
            log(f'Wrote {path}', 'ok')
            written += 1

        dpg.configure_item('calib_progress', overlay='Complete')
        dpg.set_value('calib_status', f'Backup complete, {written} file(s) written.')
        log('Calibration backup complete.', 'ok')

    except _Cancelled:
        log('Backup cancelled by user.', 'warn')
    except Exception as e:
        log(f'Backup failed: {e}', 'error')
    finally:
        try:
            if s is not None:
                s.close()
        except Exception:
            pass
        state['backuping'] = False
        state['busy'] = False
        dpg.configure_item('calib_button', label='Backup calibration')
        dpg.configure_item('calib_cancel_button', enabled=False)
        update_controls()


# ----------------------------------------------------------------------------
# Calibration restore worker
# ----------------------------------------------------------------------------
def _restore_write(s, address, chunk):
    """Send one 32-byte write packet, retrying on a checksum NAK."""
    body = pack('<I', address) + chunk
    packet = b'\x01' + body + pack('<H', sum(body) & 0xFFFF) + b'\x06'
    for attempt in range(1, RESTORE_RETRIES + 2):
        s.write(packet)
        ack = s.read(1)
        if ack == b'\x06':
            return
        if not ack:
            raise TimeoutError(f'No reply writing 0x{address:08X}')
        if ack != b'\x15':
            raise RuntimeError(
                f'Unexpected reply 0x{ack[0]:02X} writing 0x{address:08X}')
        log(f'Checksum NAK at 0x{address:08X} (attempt {attempt}).', 'warn')
    raise RuntimeError(f'Write to 0x{address:08X} failed after '
                       f'{RESTORE_RETRIES + 1} attempts')


def restore_worker(port, blobs):
    s = None
    writing = False     # True once the radio's flash may have been touched
    try:
        try:
            s = serial.Serial(port=port, baudrate=RESTORE_BAUD,
                              timeout=RESTORE_TIMEOUT, write_timeout=5)
        except Exception as e:
            log(f'Error opening serial port {port}: {e}', 'error')
            return

        log('Entering programming mode...')
        s.reset_input_buffer()
        s.write(b'PROGRAM')
        first = s.read(1)
        if first == b'Q':
            s.read(2)
            log('Radio is not in update mode! Power it off, hold PTT+PF2 '
                'while powering on, then try again.', 'error')
            return
        if first != b'\x06':
            log('Failed to start programming mode'
                + (f' (got 0x{first[0]:02X})!' if first else ' (no reply)!'),
                'error')
            return
        log('Programming mode acknowledged.', 'ok')

        # Pad each region to the bootloader's flush unit.
        regions = []
        for base, _, name in READ_REGIONS:
            data = blobs[name]
            if len(data) % RESTORE_FLUSH_UNIT:
                data += b'\xFF' * (RESTORE_FLUSH_UNIT - len(data) % RESTORE_FLUSH_UNIT)
            regions.append((base, data, name))

        total = sum(len(d) for _, d, _ in regions)
        done = 0
        start = time.time()
        writing = True
        for base, data, name in regions:
            log(f'Writing {name} region 0x{base:08X} ({len(data)} bytes)...')
            for offset in range(0, len(data), CHUNK):
                _restore_write(s, base + offset, data[offset:offset + CHUNK])
                done += CHUNK
                frac = done / total
                dpg.set_value('calib_progress', frac)
                dpg.configure_item('calib_progress',
                                   overlay=f'{frac * 100:0.1f}%  ({done}/{total})')
                dpg.set_value('calib_status', f'{name}: 0x{base + offset:08X}')
            _restore_write(s, (base & RESTORE_BLOCK_MASK) + RESTORE_MARKER_OFFSET,
                           RESTORE_MARKER)
            log(f'Marked {name} bank valid.', 'ok')

        # Leave update mode; this is also what commits the last block.
        s.write(b'\x18')
        ack = s.read(1)
        if ack != b'\x06':
            raise RuntimeError('No ACK leaving programming mode'
                               + (f' (got 0x{ack[0]:02X})' if ack else ''))
        writing = False

        dpg.configure_item('calib_progress', overlay='Complete')
        dpg.set_value('calib_status', 'Restore complete. Power-cycle the radio.')
        log(f'Calibration restore complete! Wrote {total} bytes in '
            f'{fmt_eta(time.time() - start)}. Power-cycle the radio.', 'ok')

    except Exception as e:
        log(f'Restore failed: {e}', 'error')
    finally:
        if writing:
            log('The restore did not finish, so the calibration may be only '
                'partly written. Put the radio back in update mode and run '
                'the restore again.', 'error')
            dpg.set_value('calib_status', 'Restore incomplete - run it again.')
        try:
            if s is not None:
                s.close()
        except Exception:
            pass
        state['restoring'] = False
        state['busy'] = False
        dpg.configure_item('restore_button', label='Restore calibration')
        update_controls()


# ----------------------------------------------------------------------------
# License install worker  (ported from at168-lic.py)
# ----------------------------------------------------------------------------
def license_worker(port, licbin):
    s = None
    try:
        try:
            s = serial.Serial(port=port, baudrate=LICENSE_BAUD, timeout=1)
        except Exception as e:
            log(f'Error opening serial port {port}: {e}', 'error')
            return

        log('Entering programming mode...')
        s.write(b'PROGRAM')
        if s.read(3) != b'QX\x06':
            log('Failed to start programming mode!', 'error')
            return
        log('Programming mode acknowledged.', 'ok')

        log('Writing license...')
        total = len(licbin)
        address = LICENSE_ADDRESS
        offset = 0
        start = time.time()
        while offset < total:
            if not state['licensing']:
                log('License install cancelled by user.', 'warn')
                return

            chunk = min(total - offset, LICENSE_CHUNK)
            packet = b'W' + pack('>IB', address, chunk) + licbin[offset:offset + chunk]
            packet += bytes([sum(packet[1:]) & 0xFF])
            packet += b'\x06'
            s.write(packet)
            if s.read() != b'\x06':
                log(f'Failed to write license at 0x{address:08X}!', 'error')
                return

            offset += chunk
            address += chunk

            frac = offset / total
            dpg.set_value('license_progress', frac)
            dpg.configure_item('license_progress',
                               overlay=f'{frac * 100:0.1f}%  ({offset}/{total})')

        s.write(b'END')

        elapsed = time.time() - start
        dpg.configure_item('license_progress', overlay='Complete')
        log(f'License install complete! Wrote {total} bytes in '
            f'{fmt_eta(elapsed)}.', 'ok')

    except Exception as e:
        log(f'License install failed: {e}', 'error')
    finally:
        try:
            if s is not None:
                s.close()
        except Exception:
            pass
        state['licensing'] = False
        state['busy'] = False
        dpg.configure_item('license_button', label='Install License')
        dpg.configure_item('license_cancel_button', enabled=False)
        update_controls()


# ----------------------------------------------------------------------------
# Confirmation + flash start
# ----------------------------------------------------------------------------
def confirm_flash(sender=None, app_data=None):
    """Validate selection and pop the confirmation modal."""
    if state['busy']:
        return
    port = dpg.get_value('port_combo')
    if not port:
        log('No serial port selected.', 'warn')
        return
    if state['firmware'] is None:
        log('No firmware loaded.', 'warn')
        return

    name = os.path.basename(state['firmware_path'])
    segments = state['firmware']
    size = firmware_size(segments)
    desc = port_info.get(port, '')
    layout = ''.join(f'    Segment:   0x{addr:08X}  {len(data)} bytes\n'
                     for addr, data, _ in segments) if len(segments) > 1 else ''
    ask_confirm(
        'Confirm flash', 'Flash', start_flash,
        f'This will OVERWRITE the firmware on:\n\n'
        f'    Port:      {port}\n'
        f'    Device:    {desc}\n'
        f'    Firmware:  {name}\n'
        f'    Size:      {size} bytes\n'
        f'{layout}\n'
        f'A failed or interrupted flash can brick the radio.\n'
        f'Keep the cable connected until it finishes.\n\n'
        f'Continue?')


def ask_confirm(title, ok_label, action, text):
    """Show the confirmation modal; `action` runs if the user accepts."""
    state['confirm_action'] = action
    dpg.set_value('confirm_text', text)
    dpg.configure_item('confirm_dialog', label=title, show=True)
    dpg.configure_item('confirm_ok_button', label=ok_label)


def confirm_yes(sender=None, app_data=None):
    dpg.configure_item('confirm_dialog', show=False)
    action, state['confirm_action'] = state['confirm_action'], None
    if action:
        action()


def confirm_no(sender=None, app_data=None):
    dpg.configure_item('confirm_dialog', show=False)
    state['confirm_action'] = None


def start_flash():
    if state['busy']:
        return
    port = dpg.get_value('port_combo')

    state['busy'] = True
    state['flashing'] = True
    dpg.set_value('progress_bar', 0.0)
    dpg.configure_item('progress_bar', overlay='0.0%')
    dpg.configure_item('flash_button', label='Flashing...')
    dpg.configure_item('cancel_button', enabled=True)
    update_controls()
    log(f'Starting flash on {port} at {BAUDRATE} baud...', 'info')

    worker = threading.Thread(
        target=flash_worker, args=(port, state['firmware']), daemon=True)
    state['worker'] = worker
    worker.start()


def cancel_flash(sender=None, app_data=None):
    if state['flashing']:
        state['flashing'] = False
        log('Cancelling...', 'warn')


# ----------------------------------------------------------------------------
# Backup start / cancel
# ----------------------------------------------------------------------------
def on_calib_dir(sender, app_data):
    path = app_data.get('file_path_name') or app_data.get('current_path')
    if path and os.path.isdir(path):
        state['calib_dir'] = path
        dpg.set_value('calib_dir_label', path)


def start_backup(sender=None, app_data=None):
    if state['busy']:
        return
    port = dpg.get_value('port_combo')
    if not port:
        log('No serial port selected.', 'warn')
        return
    out_dir = state['calib_dir']
    if not out_dir or not os.path.isdir(out_dir):
        log('Choose a valid output folder first.', 'warn')
        return
    prefix = dpg.get_value('calib_prefix')

    state['busy'] = True
    state['backuping'] = True
    dpg.set_value('calib_progress', 0.0)
    dpg.configure_item('calib_progress', overlay='0.0%')
    dpg.set_value('calib_status', 'Starting...')
    dpg.configure_item('calib_button', label='Backing up...')
    dpg.configure_item('calib_cancel_button', enabled=True)
    update_controls()
    log(f'Starting calibration backup on {port} at {CALIB_BAUD} baud...', 'info')

    worker = threading.Thread(
        target=backup_worker, args=(port, out_dir, prefix), daemon=True)
    state['worker'] = worker
    worker.start()


def cancel_backup(sender=None, app_data=None):
    if state['backuping']:
        state['backuping'] = False
        log('Cancelling...', 'warn')


# ----------------------------------------------------------------------------
# Calibration restore start
# ----------------------------------------------------------------------------
def confirm_restore(sender=None, app_data=None):
    if state['busy']:
        return
    port = dpg.get_value('port_combo')
    if not port:
        log('No serial port selected.', 'warn')
        return
    if len(state['restore']) != len(READ_REGIONS):
        log('Select both the calibration and device-info files first.', 'warn')
        return

    files = ''.join(
        f'    {name.capitalize() + ":":<13}{os.path.basename(state["restore"][name][0])}\n'
        for _, _, name in READ_REGIONS)
    ask_confirm(
        'Confirm restore', 'Restore', start_restore,
        f'This will OVERWRITE the calibration on:\n\n'
        f'    Port:        {port}\n'
        f'    Device:      {port_info.get(port, "")}\n'
        f'{files}\n'
        f'Only restore a backup taken from this same radio.\n'
        f'The radio must be in update mode (hold PTT+PF2 while\n'
        f'powering on). Keep the cable connected until it finishes;\n'
        f'it cannot be cancelled once started.\n\n'
        f'Continue?')


def start_restore():
    if state['busy']:
        return
    port = dpg.get_value('port_combo')
    blobs = {name: data for name, (_, data) in state['restore'].items()}

    state['busy'] = True
    state['restoring'] = True
    dpg.set_value('calib_progress', 0.0)
    dpg.configure_item('calib_progress', overlay='0.0%')
    dpg.set_value('calib_status', 'Starting...')
    dpg.configure_item('restore_button', label='Restoring...')
    update_controls()
    log(f'Starting calibration restore on {port} at {RESTORE_BAUD} baud...', 'info')

    worker = threading.Thread(
        target=restore_worker, args=(port, blobs), daemon=True)
    state['worker'] = worker
    worker.start()


# ----------------------------------------------------------------------------
# License install start / cancel
# ----------------------------------------------------------------------------
def start_license(sender=None, app_data=None):
    if state['busy']:
        return
    port = dpg.get_value('port_combo')
    if not port:
        log('No serial port selected.', 'warn')
        return
    if state['license'] is None:
        log('No license file loaded.', 'warn')
        return

    state['busy'] = True
    state['licensing'] = True
    dpg.set_value('license_progress', 0.0)
    dpg.configure_item('license_progress', overlay='0.0%')
    dpg.configure_item('license_button', label='Installing...')
    dpg.configure_item('license_cancel_button', enabled=True)
    update_controls()
    log(f'Starting license install on {port} at {LICENSE_BAUD} baud...', 'info')

    worker = threading.Thread(
        target=license_worker, args=(port, state['license']), daemon=True)
    state['worker'] = worker
    worker.start()


def cancel_license(sender=None, app_data=None):
    if state['licensing']:
        state['licensing'] = False
        log('Cancelling...', 'warn')


# ----------------------------------------------------------------------------
# UI construction
# ----------------------------------------------------------------------------
def build_ui():
    dpg.create_context()

    with dpg.file_dialog(
        directory_selector=False, show=False, callback=on_firmware_selected,
        tag='firmware_dialog', width=600, height=400):
        dpg.add_file_extension('.*')
        dpg.add_file_extension('Firmware (*.bin){.bin}', color=(120, 220, 120))
        dpg.add_file_extension('Firmware package (*.CDD *.CDI){.CDD,.cdd,.CDI,.cdi}',
                               color=(120, 220, 120))
        dpg.add_file_extension('Firmware package (*.zip){.zip,.ZIP}',
                               color=(120, 220, 120))

    with dpg.file_dialog(
        directory_selector=True, show=False, callback=on_calib_dir,
        tag='calib_dir_dialog', width=600, height=400):
        pass

    with dpg.file_dialog(
        directory_selector=False, show=False, callback=on_license_selected,
        tag='license_dialog', width=600, height=400):
        dpg.add_file_extension('.*')
        dpg.add_file_extension('License (*.bin){.bin}', color=(120, 220, 120))

    for _, _, name in READ_REGIONS:
        with dpg.file_dialog(
            directory_selector=False, show=False, callback=on_restore_selected,
            user_data=name, tag=f'restore_dialog_{name}', width=600, height=400):
            dpg.add_file_extension('.*')
            dpg.add_file_extension('Backup (*.bin){.bin}', color=(120, 220, 120))

    # Confirmation modal (hidden until a flash or restore is requested).
    with dpg.window(label='Confirm flash', modal=True, show=False,
                    tag='confirm_dialog', no_resize=True, no_move=False,
                    width=460, pos=(90, 150)):
        dpg.add_text('', tag='confirm_text')
        dpg.add_separator()
        with dpg.group(horizontal=True):
            dpg.add_button(label='Flash', tag='confirm_ok_button',
                           width=140, height=30, callback=confirm_yes)
            dpg.add_button(label='Cancel', width=140, height=30,
                           callback=confirm_no)

    with dpg.window(tag='primary'):
        # Title block
        dpg.add_text(f'Anytone D168UV firmware toolkit v{VERSION}',
                     color=(140, 190, 255))
        dpg.add_text('Copyright 2025 Dual Tachyon  -  UI by Joel Calado',
                     color=(150, 150, 150))
        dpg.add_spacer(height=2)
        dpg.add_separator()
        dpg.add_spacer(height=6)

        # Shared device selection
        with dpg.table(header_row=False, borders_innerH=False,
                       borders_outerH=False, borders_innerV=False,
                       borders_outerV=False,
                       policy=dpg.mvTable_SizingStretchProp):
            dpg.add_table_column(width_fixed=True, init_width_or_weight=82)
            dpg.add_table_column()

            with dpg.table_row():
                dpg.add_text('Serial port')
                with dpg.group(horizontal=True):
                    dpg.add_combo([], tag='port_combo', width=-104,
                                  callback=update_port_desc)
                    dpg.add_button(label='Refresh', tag='refresh_button',
                                   width=94, callback=refresh_ports)

            with dpg.table_row():
                dpg.add_text('')
                dpg.add_text('', tag='port_desc_label', color=(150, 150, 150))

        dpg.add_spacer(height=6)

        # Operation tabs
        with dpg.tab_bar():
            # -- Flash firmware --------------------------------------------
            with dpg.tab(label='Flash firmware'):
                dpg.add_spacer(height=4)
                with dpg.table(header_row=False, borders_innerH=False,
                               borders_outerH=False, borders_innerV=False,
                               borders_outerV=False,
                               policy=dpg.mvTable_SizingStretchProp):
                    dpg.add_table_column(width_fixed=True, init_width_or_weight=82)
                    dpg.add_table_column()
                    with dpg.table_row():
                        dpg.add_text('Firmware')
                        with dpg.group(horizontal=True):
                            dpg.add_button(
                                label='Browse...', tag='browse_button', width=94,
                                callback=lambda: show_file_dialog('firmware_dialog'))
                            dpg.add_text('(none selected)', tag='firmware_label',
                                         color=(200, 200, 120))

                dpg.add_spacer(height=6)
                with dpg.group(horizontal=True):
                    dpg.add_button(label='Flash Firmware', tag='flash_button',
                                   callback=confirm_flash, enabled=False,
                                   width=150, height=34)
                    dpg.add_button(label='Cancel', tag='cancel_button',
                                   callback=cancel_flash, enabled=False,
                                   width=90, height=34)

                dpg.add_spacer(height=4)
                dpg.add_progress_bar(tag='progress_bar', default_value=0.0,
                                     width=-1, overlay='')
                dpg.add_text('', tag='addr_label', color=(150, 150, 150))

            # -- Calibration (backup + restore) ----------------------------
            with dpg.tab(label='Calibration'):
                table = dict(header_row=False, borders_innerH=False,
                             borders_outerH=False, borders_innerV=False,
                             borders_outerV=False,
                             policy=dpg.mvTable_SizingStretchProp)

                # Backup
                dpg.add_spacer(height=4)
                with dpg.group(horizontal=True):
                    dpg.add_text('Backup', color=(140, 190, 255))
                    dpg.add_text('- radio powered on normally',
                                 color=(150, 150, 150))
                dpg.add_text('Saves the calibration and device-info regions to '
                             '.bin files.', color=(180, 180, 180))
                dpg.add_spacer(height=2)

                with dpg.table(**table):
                    dpg.add_table_column(width_fixed=True, init_width_or_weight=82)
                    dpg.add_table_column()

                    with dpg.table_row():
                        dpg.add_text('Save to')
                        with dpg.group(horizontal=True):
                            dpg.add_button(
                                label='Folder...', tag='calib_folder_button',
                                width=94,
                                callback=lambda: show_file_dialog('calib_dir_dialog'))
                            dpg.add_text(state['calib_dir'], tag='calib_dir_label',
                                         color=(150, 150, 150))

                    with dpg.table_row():
                        dpg.add_text('Prefix')
                        dpg.add_input_text(tag='calib_prefix',
                                           default_value='at168-calib', width=-1)

                dpg.add_spacer(height=4)
                with dpg.group(horizontal=True):
                    dpg.add_button(label='Backup calibration', tag='calib_button',
                                   callback=start_backup, enabled=False,
                                   width=170, height=34)
                    dpg.add_button(label='Cancel', tag='calib_cancel_button',
                                   callback=cancel_backup, enabled=False,
                                   width=90, height=34)

                dpg.add_spacer(height=4)
                dpg.add_separator()
                dpg.add_spacer(height=4)

                # Restore
                with dpg.group(horizontal=True):
                    dpg.add_text('Restore', color=(140, 190, 255))
                    dpg.add_text('- radio in update mode (hold PTT+PF2 while '
                                 'powering on)', color=(150, 150, 150))
                dpg.add_text('Writes a backup back to the radio it was taken '
                             'from.', color=(180, 180, 180))
                dpg.add_spacer(height=2)

                with dpg.table(**table):
                    dpg.add_table_column(width_fixed=True, init_width_or_weight=82)
                    dpg.add_table_column()
                    for _, _, name in READ_REGIONS:
                        with dpg.table_row():
                            dpg.add_text(name.capitalize())
                            with dpg.group(horizontal=True):
                                dpg.add_button(
                                    label='Browse...', width=94,
                                    tag=f'restore_browse_{name}',
                                    user_data=f'restore_dialog_{name}',
                                    callback=lambda s, a, u: show_file_dialog(u))
                                dpg.add_text('(none selected)',
                                             tag=f'restore_label_{name}',
                                             color=(200, 200, 120))

                dpg.add_spacer(height=4)
                dpg.add_button(label='Restore calibration', tag='restore_button',
                               callback=confirm_restore, enabled=False,
                               width=170, height=34)

                # Shared by both: only one of them can run at a time.
                dpg.add_spacer(height=4)
                dpg.add_progress_bar(tag='calib_progress', default_value=0.0,
                                     width=-1, overlay='')
                dpg.add_text('', tag='calib_status', color=(150, 150, 150))

            # -- Install license -------------------------------------------
            with dpg.tab(label='Install license'):
                dpg.add_spacer(height=4)
                dpg.add_text('Writes a license blob to the radio.',
                             color=(180, 180, 180))
                dpg.add_spacer(height=4)

                with dpg.table(header_row=False, borders_innerH=False,
                               borders_outerH=False, borders_innerV=False,
                               borders_outerV=False,
                               policy=dpg.mvTable_SizingStretchProp):
                    dpg.add_table_column(width_fixed=True, init_width_or_weight=82)
                    dpg.add_table_column()
                    with dpg.table_row():
                        dpg.add_text('License')
                        with dpg.group(horizontal=True):
                            dpg.add_button(
                                label='Browse...', tag='license_browse_button',
                                width=94,
                                callback=lambda: show_file_dialog('license_dialog'))
                            dpg.add_text('(none selected)', tag='license_label',
                                         color=(200, 200, 120))

                dpg.add_spacer(height=6)
                with dpg.group(horizontal=True):
                    dpg.add_button(label='Install License', tag='license_button',
                                   callback=start_license, enabled=False,
                                   width=150, height=34)
                    dpg.add_button(label='Cancel', tag='license_cancel_button',
                                   callback=cancel_license, enabled=False,
                                   width=90, height=34)

                dpg.add_spacer(height=4)
                dpg.add_progress_bar(tag='license_progress', default_value=0.0,
                                     width=-1, overlay='')

        dpg.add_spacer(height=6)
        dpg.add_separator()
        dpg.add_spacer(height=4)

        # Shared log
        dpg.add_text('Log')
        with dpg.child_window(tag='log_window', height=-1, width=-1,
                              border=True):
            pass

    dpg.create_viewport(title=f'AT168 Flasher v{VERSION}', width=600, height=760,
                        min_width=520, min_height=640)
    dpg.setup_dearpygui()
    dpg.set_primary_window('primary', True)
    dpg.show_viewport()

    log('Ready. Select a serial port, then flash firmware or back up calibration.')
    refresh_ports(quiet=True)

    dpg.start_dearpygui()
    dpg.destroy_context()


if __name__ == '__main__':
    build_ui()
