#!/usr/bin/env python3

# Copyright 2025 Dual Tachyon
# https://github.com/DualTachyon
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

from struct import pack, unpack

import os
import serial
import sys

BASE_ADDRESS = 0x08004000
CHUNK = 32

# Official firmware ships as a .CDD (segment data), a .CDI (one 278-byte
# record per segment: 256-byte name, then <IIIIIH> flash address, size, offset
# into the CDD, ...) and a .spi (CDD length + model string). The CDI is needed
# to put each segment at its own address; raw .bin files go to BASE_ADDRESS.
CDI_RECORD_SIZE = 278
CDI_NAME_SIZE = 256
SPI_MODEL_OFFSET = 14
EXPECTED_MODEL = b'D168UV'

def fail(msg):
    print(msg)
    print('')
    sys.exit(1)

def find_sibling(path, ext):
    folder = os.path.dirname(path) or '.'
    want = (os.path.splitext(os.path.basename(path))[0] + ext).lower()
    for name in os.listdir(folder):
        if name.lower() == want:
            return os.path.join(folder, name)
    return None

def load_package(path):
    cdd_path = find_sibling(path, '.cdd')
    cdi_path = find_sibling(path, '.cdi')
    if not cdd_path or not cdi_path:
        fail('Firmware package needs both a .CDD and a .CDI with the same name')
    cdd = open(cdd_path, 'rb').read()
    cdi = open(cdi_path, 'rb').read()

    spi_path = find_sibling(path, '.spi')
    if spi_path:
        spi = open(spi_path, 'rb').read()
        if not spi[SPI_MODEL_OFFSET:].startswith(EXPECTED_MODEL):
            fail('Firmware is for model "%s", not %s' % (
                spi[SPI_MODEL_OFFSET:SPI_MODEL_OFFSET + 12].decode('ascii', 'replace').strip(),
                EXPECTED_MODEL.decode()))
        if len(spi) >= 10 and unpack('<I', spi[6:10])[0] != len(cdd):
            print('Warning: .spi size does not match the .CDD')
    else:
        print('Warning: no .spi file, cannot verify the target model')

    if not cdi or len(cdi) % CDI_RECORD_SIZE:
        fail('Invalid .CDI: %d bytes, expected a multiple of %d' % (len(cdi), CDI_RECORD_SIZE))
    segments = []
    for i in range(0, len(cdi), CDI_RECORD_SIZE):
        rec = cdi[i : i + CDI_RECORD_SIZE]
        name = rec[:CDI_NAME_SIZE].split(b'\x00')[0].decode('ascii', 'replace').strip()
        address, size, offset = unpack('<III', rec[CDI_NAME_SIZE : CDI_NAME_SIZE + 12])
        if size == 0 or offset + size > len(cdd):
            fail('Segment %s does not fit in the .CDD' % name)
        if address < BASE_ADDRESS:
            fail('Segment %s targets %08X, below the bootloader end %08X' % (name, address, BASE_ADDRESS))
        segments.append((address, cdd[offset : offset + size], name))

    ordered = sorted(segments)
    for (a1, d1, n1), (a2, d2, n2) in zip(ordered, ordered[1:]):
        if a1 + -(-len(d1) // CHUNK) * CHUNK > a2:
            fail('Segments %s and %s overlap' % (n1, n2))
    return segments

print('Anytone D168UV raw firmware flasher. Copyright 2025 Dual Tachyon')
print('')

if len(sys.argv) != 3:
    print('Usage: %s <serial port> <firmware .bin, or .CDD/.CDI package>' % sys.argv[0])
    print('')
    sys.exit(1)

try:
    if os.path.splitext(sys.argv[2])[1].lower() in ('.cdd', '.cdi', '.spi'):
        segments = load_package(sys.argv[2])
    else:
        segments = [(BASE_ADDRESS, open(sys.argv[2], 'rb').read(), os.path.basename(sys.argv[2]))]
except (OSError, ValueError):
    fail('Error trying to load firmware binary')

for address, data, name in segments:
    print('%s: %08X, %d bytes' % (name, address, len(data)))
print('')

try:
    s = serial.Serial(port=sys.argv[1], baudrate=4000000, timeout=1)
except:
    print('Error trying to open serial port')
    print('')
    sys.exit(1)

s.write(b'UPDATE')
r = s.read()
if r != b'\x06':
    print('Failed to start update mode!')
    print('')
    sys.exit(1)

for address, firmware, name in segments:
    if len(firmware) % CHUNK > 0:
        firmware += b'\x00' * (CHUNK - (len(firmware) % CHUNK))

    offset = 0
    while offset != len(firmware):
        body = pack('<I', address + offset) + firmware[offset : offset + CHUNK]
        checksum = sum(body)
        packet = b'\x01' + body + pack('<H', checksum) + b'\x06'
        print('\rUpdating %08X' % (address + offset), end='')
        s.write(packet)
        r = s.read()
        if r != b'\x06':
            print('Failed to update!')
            print('')
            sys.exit(1)
        offset += CHUNK

s.write(b'\x18')

print('\rUpdate complete! ')
print('')

sys.exit(0)

