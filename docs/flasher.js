// Copyright 2025 Dual Tachyon
// https://github.com/DualTachyon
//
// Web Serial interface by Joel Calado
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
//     Unless required by applicable law or agreed to in writing, software
//     distributed under the License is distributed on an "AS IS" BASIS,
//     WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//     See the License for the specific language governing permissions and
//     limitations under the License.

'use strict';

// ----------------------------------------------------------------------------
// Flashing protocol (UPDATE / WRITE)
// ----------------------------------------------------------------------------
const BASE_ADDRESS = 0x08004000;
const BAUDRATE = 4000000;
const CHUNK = 32;
const FLASH_TIMEOUT = 1000;      // ms

// Firmware size sanity bounds (see the Python GUI for rationale).
const FW_MIN_SIZE = 16 * 1024;
const FW_MAX_SIZE = 4 * 1024 * 1024;

// Official firmware ships as a .CDD (segment data), a .CDI (one 278-byte
// record per segment: 256-byte name, then <IIIIIH> flash address, size, offset
// into the CDD, ...) and a .spi (CDD length + model string). Flashing a
// multi-segment CDD as one raw image puts every segment after the first at
// the wrong address, so a CDD is only accepted together with its CDI.
const CDI_RECORD_SIZE = 278;
const CDI_NAME_SIZE = 256;
const SPI_MODEL_OFFSET = 14;
const EXPECTED_MODEL = 'D168UV';

// ----------------------------------------------------------------------------
// Calibration backup protocol (PROGRAM / READ)
// ----------------------------------------------------------------------------
const CALIB_BAUD = 921600;
const CALIB_TIMEOUT = 3000;      // ms, reset whenever data arrives
const READ_CHUNK = 128;
const EXPECTED_DEVICE_ID = new Uint8Array([
  ...new TextEncoder().encode('ID168UV'), 0x00,
  ...new TextEncoder().encode('V100'), 0x00, 0x00, 0x06,
]);
const READ_REGIONS = [
  [0x02F60000, 2048, 'calibration'],
  [0x02FA0000, 512, 'device-info'],
];

// ----------------------------------------------------------------------------
// Calibration restore protocol (PROGRAM in update mode / WRITE)
//
// Writes the READ_REGIONS blobs back. The radio must be in update mode (hold
// PTT+PF2 while powering on); in normal mode PROGRAM answers 'QX\x06' instead
// of a bare ACK. Each region is padded with 0xFF to the bootloader's flush
// unit, and its flash bank is then marked valid with a marker packet.
// ----------------------------------------------------------------------------
const RESTORE_BAUD = 921600;
const RESTORE_TIMEOUT = 5000;    // ms
const RESTORE_RETRIES = 3;       // per packet, on a checksum NAK
const RESTORE_FLUSH_UNIT = 1024;
const RESTORE_BLOCK_MASK = 0xFFFE0000;
const RESTORE_MARKER_OFFSET = 0x1FFE0;
const RESTORE_MARKER = new Uint8Array(CHUNK).fill(0xFF);
RESTORE_MARKER.set([0x55, 0x55, 0xAA, 0xAA], CHUNK - 4);
// Region name -> the file input that supplies it.
const RESTORE_INPUTS = { 'calibration': 'rst-calib', 'device-info': 'rst-dev' };

// ----------------------------------------------------------------------------
// License install protocol (PROGRAM / WRITE)
// ----------------------------------------------------------------------------
const LICENSE_BAUD = 4000000;
const LICENSE_SIZE = 96;
const LICENSE_ADDRESS = 0x2EC0000;
const LICENSE_CHUNK = 16;
const LICENSE_TIMEOUT = 1000;    // ms

const ACK = 0x06;
const NAK = 0x15;

class Cancelled extends Error {}
class Timeout extends Error {}

// ----------------------------------------------------------------------------
// Shared state
// ----------------------------------------------------------------------------
const state = {
  port: null,
  firmware: null,     // {name, size, segments: [{address, data, name}]}
  license: null,      // {name, data: Uint8Array}
  restore: {},        // region name -> {name, data: Uint8Array}
  busy: false,
  cancel: false,      // set by any Cancel button; checked by the running job
};

const $ = (id) => document.getElementById(id);

function log(msg, level = 'info') {
  const stamp = new Date().toTimeString().slice(0, 8);
  const line = document.createElement('div');
  line.className = level;
  line.textContent = `[${stamp}] ${msg}`;
  const el = $('log');
  el.appendChild(line);
  el.scrollTop = el.scrollHeight;
}

const hex8 = (n) => '0x' + (n >>> 0).toString(16).toUpperCase().padStart(8, '0');
const hex2 = (n) => '0x' + n.toString(16).toUpperCase().padStart(2, '0');

function fmtEta(seconds) {
  seconds = Math.floor(seconds);
  if (seconds >= 60) return `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, '0')}s`;
  return `${seconds}s`;
}

const sum = (bytes) => bytes.reduce((a, b) => a + b, 0);
const ascii = (s) => new TextEncoder().encode(s);

// ----------------------------------------------------------------------------
// Serial link: wraps a Web Serial port with a buffered, timeout-aware reader.
//
// Web Serial only gives us a stream of arbitrarily sized chunks, so a
// background loop drains it into a byte buffer and recv(n) waits for enough
// bytes to arrive (or the timeout / cancel flag to fire).
// ----------------------------------------------------------------------------
class Link {
  constructor(port) {
    this.port = port;
    this.buf = new Uint8Array(0);
    this.waiter = null;
    this.error = null;
  }

  async open(baudRate) {
    await this.port.open({ baudRate, dataBits: 8, parity: 'none', stopBits: 1, bufferSize: 16 * 1024 * 1024 });
    this.writer = this.port.writable.getWriter();
    this.reader = this.port.readable.getReader();
    this.loop = this.readLoop();
  }

  async readLoop() {
    try {
      for (;;) {
        const { value, done } = await this.reader.read();
        if (done) break;
        if (value && value.length) {
          const merged = new Uint8Array(this.buf.length + value.length);
          merged.set(this.buf);
          merged.set(value, this.buf.length);
          this.buf = merged;
          this.wake();
        }
      }
    } catch (e) {
      this.error = e;
      this.wake();
    }
  }

  wake() {
    if (this.waiter) {
      const w = this.waiter;
      this.waiter = null;
      w();
    }
  }

  async send(bytes) {
    await this.writer.write(bytes);
  }

  // Read exactly n bytes. The timeout restarts whenever new data arrives,
  // matching the Python backup worker's behaviour.
  async recv(n, timeoutMs) {
    let deadline = performance.now() + timeoutMs;
    let have = this.buf.length;
    while (this.buf.length < n) {
      if (state.cancel) throw new Cancelled();
      if (this.error) throw this.error;
      const remaining = deadline - performance.now();
      if (remaining <= 0) throw new Timeout(`Timeout waiting for ${n} bytes; got ${this.buf.length}`);
      await new Promise((resolve) => {
        const t = setTimeout(() => { this.waiter = null; resolve(); }, Math.min(remaining, 100));
        this.waiter = () => { clearTimeout(t); resolve(); };
      });
      if (this.buf.length > have) {
        have = this.buf.length;
        deadline = performance.now() + timeoutMs;
      }
    }
    const out = this.buf.slice(0, n);
    this.buf = this.buf.slice(n);
    return out;
  }

  // Like recv(), but returns null instead of throwing on timeout.
  async tryRecv(n, timeoutMs) {
    try {
      return await this.recv(n, timeoutMs);
    } catch (e) {
      if (e instanceof Timeout) return null;
      throw e;
    }
  }

  async close() {
    try { await this.reader.cancel(); } catch (e) { /* ignore */ }
    try { await this.loop; } catch (e) { /* ignore */ }
    try { this.reader.releaseLock(); } catch (e) { /* ignore */ }
    try { this.writer.releaseLock(); } catch (e) { /* ignore */ }
    try { await this.port.close(); } catch (e) { /* ignore */ }
  }
}

const equalBytes = (a, b) => a && a.length === b.length && a.every((v, i) => v === b[i]);

// ----------------------------------------------------------------------------
// WebUSB CDC-ACM port: the subset of the Web Serial SerialPort interface that
// Link uses, implemented over WebUSB.
//
// Chrome on Android exposes Web Serial, but most phones list no wired serial
// ports, while WebUSB works there. The radio's MCU (Artery, 2e3c:5740) speaks
// plain CDC-ACM, so it can be driven directly without any adapter driver.
// ----------------------------------------------------------------------------
const CDC_SET_LINE_CODING = 0x20;
const CDC_SET_CONTROL_LINE_STATE = 0x22;
const USB_READ_SIZE = 16384;

class UsbSerialPort {
  constructor(device) {
    this.device = device;
    this.readable = null;
    this.writable = null;
  }

  getInfo() {
    return { usbVendorId: this.device.vendorId, usbProductId: this.device.productId };
  }

  findInterfaces() {
    let control = null;
    let data = null;
    for (const iface of this.device.configuration.interfaces) {
      const alt = iface.alternates[0];
      if (alt.interfaceClass === 0x02 && !control) control = iface;
      if (alt.interfaceClass === 0x0a && !data) data = iface;
    }
    if (!data) throw new Error('No CDC data interface on this USB device');
    const eps = data.alternates[0].endpoints;
    const inEp = eps.find((e) => e.direction === 'in' && e.type === 'bulk');
    const outEp = eps.find((e) => e.direction === 'out' && e.type === 'bulk');
    if (!inEp || !outEp) throw new Error('CDC data interface has no bulk endpoints');
    return { control, data, inEp, outEp };
  }

  async open({ baudRate, dataBits = 8, stopBits = 1, parity = 'none' }) {
    const dev = this.device;
    await dev.open();
    if (!dev.configuration) await dev.selectConfiguration(1);
    const { control, data, inEp, outEp } = this.findInterfaces();
    // The control interface carries the line-coding requests; when it is
    // missing, send them to the data interface instead.
    const ctrlNum = (control || data).interfaceNumber;
    if (control) await dev.claimInterface(control.interfaceNumber);
    await dev.claimInterface(data.interfaceNumber);

    const coding = new DataView(new ArrayBuffer(7));
    coding.setUint32(0, baudRate, true);
    coding.setUint8(4, stopBits === 2 ? 2 : 0);
    coding.setUint8(5, { none: 0, odd: 1, even: 2 }[parity] ?? 0);
    coding.setUint8(6, dataBits);
    const setup = (request, value) => ({ requestType: 'class', recipient: 'interface', request, value, index: ctrlNum });
    await dev.controlTransferOut(setup(CDC_SET_LINE_CODING, 0), coding.buffer);
    await dev.controlTransferOut(setup(CDC_SET_CONTROL_LINE_STATE, 0x03)); // DTR | RTS

    let closed = false;
    this.stop = () => { closed = true; };
    this.readable = new ReadableStream({
      pull: async (ctl) => {
        for (;;) {
          let res;
          try {
            res = await dev.transferIn(inEp.endpointNumber, USB_READ_SIZE);
          } catch (e) {
            if (!closed) ctl.error(e);
            return;
          }
          if (res.status === 'stall') {
            await dev.clearHalt('in', inEp.endpointNumber);
            continue;
          }
          if (res.data && res.data.byteLength) {
            ctl.enqueue(new Uint8Array(res.data.buffer, res.data.byteOffset, res.data.byteLength).slice());
            return;
          }
        }
      },
      cancel: () => { closed = true; },
    });
    this.writable = new WritableStream({
      write: async (chunk) => {
        const res = await dev.transferOut(outEp.endpointNumber, chunk);
        if (res.status !== 'ok') throw new Error(`USB write failed: ${res.status}`);
      },
    });
  }

  async close() {
    if (this.stop) this.stop();
    this.readable = null;
    this.writable = null;
    try { await this.device.close(); } catch (e) { /* ignore */ }
  }
}

// Android lists no wired ports through Web Serial on most phones, so use
// WebUSB there (and anywhere Web Serial is missing).
const useUsb = 'usb' in navigator
  && (!('serial' in navigator) || /Android/i.test(navigator.userAgent));

// Keep one wrapper per USBDevice so port identity survives refreshes.
const usbPorts = new Map();
function usbPort(device) {
  if (!usbPorts.has(device)) usbPorts.set(device, new UsbSerialPort(device));
  return usbPorts.get(device);
}

const isCdc = (device) => device.configuration?.interfaces.some(
  (i) => i.alternates[0].interfaceClass === 0x0a) ?? true;

async function getGrantedPorts() {
  if (!useUsb) return navigator.serial.getPorts();
  const devices = await navigator.usb.getDevices();
  return devices.filter(isCdc).map(usbPort);
}

async function requestNewPort() {
  if (!useUsb) return navigator.serial.requestPort();
  const device = await navigator.usb.requestDevice({
    filters: [{ vendorId: 0x2e3c }, { classCode: 0x02 }],
  });
  return usbPort(device);
}

// ----------------------------------------------------------------------------
// Port selection
// ----------------------------------------------------------------------------
// Common USB-serial bridge vendors, for the description under the combo.
const USB_VENDORS = {
  0x0403: 'FTDI',
  0x067b: 'Prolific',
  0x10c4: 'Silicon Labs CP210x',
  0x1a86: 'WCH CH34x',
  0x0483: 'STMicroelectronics',
  0x2e3c: 'Artery (radio built-in USB)',
};

// Granted ports, in the order shown in the combo.
let ports = [];

function describePort(port) {
  const info = port.getInfo();
  if (info.usbVendorId === undefined) return 'Serial port';
  const h = (n) => n.toString(16).padStart(4, '0');
  return `USB serial ${h(info.usbVendorId)}:${h(info.usbProductId)}`;
}

function portDetail(port) {
  const info = port.getInfo();
  if (info.usbVendorId === undefined) return 'Bluetooth or built-in serial port';
  const vendor = USB_VENDORS[info.usbVendorId];
  return vendor ? `${vendor} USB serial adapter` : 'USB serial adapter';
}

function setPort(port) {
  state.port = port;
  $('port-select').value = port ? String(ports.indexOf(port)) : '';
  $('port-desc').textContent = port ? portDetail(port) : '';
  updateControls();
}

// Rebuilds the combo from the ports this site has been granted, keeping the
// current selection when it is still present.
async function refreshPorts() {
  ports = await getGrantedPorts();
  const select = $('port-select');
  select.replaceChildren();
  if (!ports.length) {
    select.add(new Option('(no port selected)', ''));
  }
  ports.forEach((port, i) => {
    const dupes = ports.filter((p) => describePort(p) === describePort(port));
    const suffix = dupes.length > 1 ? ` #${dupes.indexOf(port) + 1}` : '';
    select.add(new Option(describePort(port) + suffix, String(i)));
  });
  if (state.busy) return;
  setPort(ports.includes(state.port) ? state.port : ports[0] || null);
}

async function selectPort() {
  try {
    const port = await requestNewPort();
    await refreshPorts();
    setPort(port);
    log(`Selected ${describePort(port)}.`);
  } catch (e) {
    if (e.name !== 'NotFoundError') log(`Could not select port: ${e.message}`, 'error');
  }
}

// ----------------------------------------------------------------------------
// Control enable/disable (shared lock)
// ----------------------------------------------------------------------------
function updateControls() {
  const busy = state.busy;
  const portOk = !!state.port;
  $('port-button').disabled = busy;
  $('port-select').disabled = busy || !ports.length;
  $('fw-file').disabled = busy;
  $('fw-button').disabled = busy || !portOk || !state.firmware;
  $('calib-prefix').disabled = busy;
  $('calib-button').disabled = busy || !portOk;
  for (const id of Object.values(RESTORE_INPUTS)) $(`${id}-file`).disabled = busy;
  $('rst-button').disabled = busy || !portOk
    || READ_REGIONS.some(([, , name]) => !state.restore[name]);
  $('lic-file').disabled = busy;
  $('lic-button').disabled = busy || !portOk || !state.license;
}

// Wraps a long-running job: takes the shared lock, toggles the job's cancel
// button (null for jobs that cannot be cancelled), and always releases
// everything when the job finishes.
async function runJob(cancelId, job) {
  if (state.busy) return;
  state.busy = true;
  state.cancel = false;
  if (cancelId) $(cancelId).disabled = false;
  updateControls();
  try {
    await job();
  } finally {
    state.busy = false;
    state.cancel = false;
    if (cancelId) $(cancelId).disabled = true;
    updateControls();
  }
}

async function openLink(baud) {
  const link = new Link(state.port);
  try {
    await link.open(baud);
  } catch (e) {
    log(`Error opening serial port: ${e.message}`, 'error');
    return null;
  }
  return link;
}

// ----------------------------------------------------------------------------
// File selection
// ----------------------------------------------------------------------------
async function readFile(input) {
  const file = input.files[0];
  if (!file) return null;
  return { name: file.name, data: new Uint8Array(await file.arrayBuffer()) };
}

// Minimal zip reader for official firmware archives: stored and deflated
// entries only (DecompressionStream ships in every Web Serial browser).
async function unzip(data) {
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  let eocd = -1;
  for (let i = data.length - 22; i >= Math.max(0, data.length - 22 - 0xFFFF); i--) {
    if (view.getUint32(i, true) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) throw new Error('not a zip file');
  const count = view.getUint16(eocd + 10, true);
  let p = view.getUint32(eocd + 16, true);
  const files = [];
  for (let i = 0; i < count; i++) {
    if (view.getUint32(p, true) !== 0x02014b50) throw new Error('corrupt zip directory');
    const method = view.getUint16(p + 10, true);
    const compSize = view.getUint32(p + 20, true);
    const nameLen = view.getUint16(p + 28, true);
    const local = view.getUint32(p + 42, true);
    const name = new TextDecoder().decode(data.subarray(p + 46, p + 46 + nameLen));
    p += 46 + nameLen + view.getUint16(p + 30, true) + view.getUint16(p + 32, true);
    if (name.endsWith('/')) continue;
    const at = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
    const raw = data.subarray(at, at + compSize);
    let body;
    if (method === 0) body = raw.slice();
    else if (method === 8) {
      const stream = new Blob([raw]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
      body = new Uint8Array(await new Response(stream).arrayBuffer());
    } else throw new Error(`unsupported compression in ${name}`);
    files.push({ name: name.split('/').pop(), data: body });
  }
  return files;
}

const extOf = (name) => (name.match(/\.[^.]+$/) || [''])[0].toLowerCase();
const stemOf = (name) => name.replace(/\.[^.]+$/, '');

// Splits a CDD into segments using its CDI. Throws for anything unsafe.
function parseCdi(cdi, cdd) {
  if (!cdi.length || cdi.length % CDI_RECORD_SIZE) {
    throw new Error(`CDI is ${cdi.length} bytes, expected a multiple of ${CDI_RECORD_SIZE}.`);
  }
  const segments = [];
  for (let i = 0; i < cdi.length; i += CDI_RECORD_SIZE) {
    const rec = cdi.subarray(i, i + CDI_RECORD_SIZE);
    const raw = rec.subarray(0, CDI_NAME_SIZE);
    const nul = raw.indexOf(0);
    const name = new TextDecoder().decode(nul < 0 ? raw : raw.subarray(0, nul)).trim();
    const view = new DataView(rec.buffer, rec.byteOffset + CDI_NAME_SIZE);
    const address = view.getUint32(0, true);
    const size = view.getUint32(4, true);
    const offset = view.getUint32(8, true);
    if (size === 0) throw new Error(`Segment "${name}" is empty.`);
    if (offset + size > cdd.length) {
      throw new Error(`Segment "${name}" runs past the end of the CDD.`);
    }
    if (address < BASE_ADDRESS) {
      throw new Error(`Segment "${name}" targets ${hex8(address)}, below ${hex8(BASE_ADDRESS)} (bootloader).`);
    }
    segments.push({ address, data: cdd.subarray(offset, offset + size), name });
  }
  // Segments are written padded to CHUNK, so check overlap on padded ends.
  const ordered = [...segments].sort((a, b) => a.address - b.address);
  for (let i = 1; i < ordered.length; i++) {
    const prev = ordered[i - 1];
    if (prev.address + Math.ceil(prev.data.length / CHUNK) * CHUNK > ordered[i].address) {
      throw new Error(`Segments "${prev.name}" and "${ordered[i].name}" overlap.`);
    }
  }
  return segments;
}

// Turns the picked files (a .bin, a .zip, or CDD + CDI [+ spi]) into
// {name, segments} plus [message, level] warnings. Throws on errors.
async function loadFirmware(files) {
  let picked = [];
  for (const f of files) {
    if (extOf(f.name) === '.zip') picked.push(...await unzip(f.data));
    else picked.push(f);
  }
  const byExt = {};
  for (const f of picked) {
    const ext = extOf(f.name);
    if (byExt[ext]) throw new Error(`More than one ${ext} file selected.`);
    byExt[ext] = f;
  }
  const warnings = [];
  const sizeWarnings = (size) => {
    if (size < FW_MIN_SIZE) warnings.push([`Firmware is only ${size} bytes - is this the right file?`, 'warn']);
    if (size > FW_MAX_SIZE) warnings.push([`Firmware is ${size} bytes - larger than expected, check the file.`, 'warn']);
  };

  const { '.cdd': cdd, '.cdi': cdi, '.spi': spi } = byExt;
  if (!cdd && !cdi && !spi) {
    if (picked.length !== 1) throw new Error('Select one .bin, a firmware .zip, or the .CDD and .CDI together.');
    const fw = picked[0];
    if (!fw.data.length) throw new Error('Firmware file is empty - cannot flash.');
    sizeWarnings(fw.data.length);
    return { fw: { name: fw.name, segments: [{ address: BASE_ADDRESS, data: fw.data, name: fw.name }] }, warnings };
  }
  if (!cdd || !cdi) {
    throw new Error(`Firmware package is missing its ${cdd ? '.CDI' : '.CDD'} file - select the .CDD and .CDI together (or the .zip).`);
  }
  sizeWarnings(cdd.data.length);
  if (spi) {
    const model = new TextDecoder().decode(spi.data.subarray(SPI_MODEL_OFFSET, SPI_MODEL_OFFSET + 12)).trim();
    if (!model.startsWith(EXPECTED_MODEL)) {
      throw new Error(`Firmware is for model "${model}", not ${EXPECTED_MODEL} - refusing to flash.`);
    }
    if (spi.data.length >= 10) {
      const spiSize = new DataView(spi.data.buffer, spi.data.byteOffset).getUint32(6, true);
      if (spiSize !== cdd.data.length) {
        warnings.push([`SPI says the CDD is ${spiSize} bytes but it is ${cdd.data.length} - package may be corrupt.`, 'warn']);
      }
    }
  } else {
    warnings.push(['No .spi file selected - cannot verify the target model.', 'warn']);
  }
  const segments = parseCdi(cdi.data, cdd.data);
  const used = segments.reduce((a, seg) => a + seg.data.length, 0);
  if (used !== cdd.data.length) {
    warnings.push([`CDI segments cover ${used} of ${cdd.data.length} CDD bytes.`, 'warn']);
  }
  return { fw: { name: stemOf(cdd.name), segments }, warnings };
}

async function onFirmwareSelected() {
  state.firmware = null;
  $('fw-label').textContent = '(none selected)';
  const input = $('fw-file');
  if (!input.files.length) { updateControls(); return; }

  let result;
  try {
    const files = await Promise.all([...input.files].map(
      async (file) => ({ name: file.name, data: new Uint8Array(await file.arrayBuffer()) })));
    result = await loadFirmware(files);
  } catch (e) {
    log(`Error loading firmware: ${e.message}`, 'error');
    $('fw-label').textContent = '(invalid file)';
    updateControls();
    return;
  }
  const { fw, warnings } = result;
  for (const [msg, level] of warnings) log(msg, level);

  fw.size = fw.segments.reduce((a, seg) => a + seg.data.length, 0);
  const count = fw.segments.length > 1 ? `, ${fw.segments.length} segments` : '';
  state.firmware = fw;
  $('fw-label').textContent = `${fw.name} (${fw.size} bytes${count})`;
  if (fw.segments.length > 1) {
    for (const seg of fw.segments) log(`  ${seg.name}: ${hex8(seg.address)}, ${seg.data.length} bytes`);
  }
  if (!warnings.length) log(`Loaded firmware "${fw.name}" (${fw.size} bytes${count}).`, 'ok');
  updateControls();
}

async function onLicenseSelected() {
  let lic;
  try {
    lic = await readFile($('lic-file'));
  } catch (e) {
    log(`Error loading license: ${e.message}`, 'error');
    return;
  }
  state.license = null;
  $('lic-label').textContent = '(none selected)';
  if (!lic) { updateControls(); return; }

  if (lic.data.length !== LICENSE_SIZE) {
    log(`Invalid license file: ${lic.data.length} bytes (expected ${LICENSE_SIZE}).`, 'error');
    $('lic-label').textContent = '(invalid file)';
    updateControls();
    return;
  }
  state.license = lic;
  $('lic-label').textContent = `${lic.name} (${lic.data.length} bytes)`;
  log(`Loaded license "${lic.name}" (${lic.data.length} bytes).`, 'ok');
  updateControls();
}

async function onRestoreSelected(region) {
  const id = RESTORE_INPUTS[region];
  const size = READ_REGIONS.find(([, , name]) => name === region)[1];
  const label = $(`${id}-label`);
  delete state.restore[region];
  label.textContent = '(none selected)';

  let file = null;
  let error = null;
  try {
    file = await readFile($(`${id}-file`));
  } catch (e) {
    error = `Error loading ${region} file: ${e.message}`;
  }
  if (file && file.data.length !== size) {
    error = `Invalid ${region} file: ${file.data.length} bytes (expected exactly ${size}).`;
  } else if (file && file.data.every((b) => b === file.data[0])) {
    // An erased or zeroed dump would wipe the radio's real values.
    error = `Invalid ${region} file: every byte is ${hex2(file.data[0])} - this is not a real backup.`;
  }

  if (error) {
    log(error, 'error');
    label.textContent = '(invalid file)';
  } else if (file) {
    state.restore[region] = file;
    label.textContent = `${file.name} (${file.data.length} bytes)`;
    log(`Loaded ${region} "${file.name}" (${file.data.length} bytes).`, 'ok');
  }
  updateControls();
}

// Shows the in-page confirmation modal; resolves true when the OK button
// (labelled okLabel) is chosen.
function confirmDialog(text, title = 'Confirm flash', okLabel = 'Flash') {
  const dialog = $('confirm-dialog');
  $('confirm-title').textContent = title;
  $('confirm-ok').textContent = okLabel;
  $('confirm-text').textContent = text;
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'ok'), { once: true });
  });
}

// ----------------------------------------------------------------------------
// Flashing
// ----------------------------------------------------------------------------
async function flash() {
  const fw = state.firmware;
  const ok = await confirmDialog(
    `This will OVERWRITE the firmware on:\n\n` +
    `    Device:    ${describePort(state.port)}\n` +
    `    Firmware:  ${fw.name}\n` +
    `    Size:      ${fw.size} bytes\n` +
    (fw.segments.length > 1
      ? fw.segments.map((seg) => `    Segment:   ${hex8(seg.address)}  ${seg.data.length} bytes\n`).join('')
      : '') + '\n' +
    `A failed or interrupted flash can brick the radio.\n` +
    `Keep the cable connected until it finishes.`);
  if (!ok) return;

  await runJob('fw-cancel', async () => {
    const progress = $('fw-progress');
    const status = $('fw-status');
    progress.value = 0;
    status.textContent = '';
    log(`Starting flash at ${BAUDRATE} baud...`);

    const link = await openLink(BAUDRATE);
    if (!link) return;
    try {
      log('Entering update mode...');
      await link.send(ascii('UPDATE'));
      const r = await link.tryRecv(1, FLASH_TIMEOUT);
      if (!r || r[0] !== ACK) {
        log('Failed to start update mode!', 'error');
        return;
      }
      log('Update mode acknowledged.', 'ok');

      // Pad each segment to a multiple of the chunk size.
      const segments = fw.segments.map((seg) => {
        const data = new Uint8Array(Math.ceil(seg.data.length / CHUNK) * CHUNK);
        data.set(seg.data);
        return { ...seg, data };
      });
      const total = segments.reduce((a, seg) => a + seg.data.length, 0);

      const start = performance.now();
      let lastUi = 0;
      let done = 0;
      for (const seg of segments) {
        if (segments.length > 1) log(`Writing ${seg.name} at ${hex8(seg.address)} (${seg.data.length} bytes)...`);
        for (let offset = 0; offset < seg.data.length; offset += CHUNK) {
          if (state.cancel) {
            log('Flashing cancelled by user.', 'warn');
            return;
          }
          const address = seg.address + offset;

          // 0x01 | addr (LE u32) | 32 data bytes | checksum (LE u16) | 0x06
          const packet = new Uint8Array(1 + 4 + CHUNK + 2 + 1);
          const view = new DataView(packet.buffer);
          packet[0] = 0x01;
          view.setUint32(1, address, true);
          packet.set(seg.data.subarray(offset, offset + CHUNK), 5);
          view.setUint16(5 + CHUNK, sum(packet.subarray(1, 5 + CHUNK)), true);
          packet[packet.length - 1] = ACK;

          await link.send(packet);
          const ack = await link.tryRecv(1, FLASH_TIMEOUT);
          if (!ack || ack[0] !== ACK) {
            const got = ack ? `got ${hex2(ack[0])}` : 'no response';
            log(`Failed to update at ${hex8(address)} (offset ${hex8(offset)}): ${got}.`, 'error');
            log(`Packet: ${[...packet].map((b) => b.toString(16).padStart(2, '0')).join(' ')}`, 'error');
            return;
          }

          // Throttle UI updates.
          done += CHUNK;
          const now = performance.now();
          if (now - lastUi >= 100 || done === total) {
            lastUi = now;
            const elapsed = (now - start) / 1000;
            const rate = elapsed > 0 ? done / elapsed : 0;
            const eta = rate > 0 ? (total - done) / rate : 0;
            progress.value = done / total;
            status.textContent =
              `${(done / total * 100).toFixed(1)}% (${done}/${total})  ` +
              `${hex8(address + CHUNK)}  ${(rate / 1024).toFixed(1)} KB/s  ETA ${fmtEta(eta)}`;
          }
        }
      }

      // Leave update mode.
      await link.send(new Uint8Array([0x18]));

      const elapsed = (performance.now() - start) / 1000;
      status.textContent = 'Complete';
      log(`Update complete! Wrote ${total} bytes in ${fmtEta(elapsed)}.`, 'ok');
    } catch (e) {
      if (e instanceof Cancelled) log('Flashing cancelled by user.', 'warn');
      else log(`Flash failed: ${e.message}`, 'error');
    } finally {
      await link.close();
    }
  });
}

// ----------------------------------------------------------------------------
// Calibration backup
// ----------------------------------------------------------------------------
async function calibReadBlock(link, addr, length) {
  const cmd = new Uint8Array(6);
  cmd[0] = 0x52; // 'R'
  new DataView(cmd.buffer).setUint32(1, addr, false);
  cmd[5] = length & 0xFF;
  await link.send(cmd);

  // 'W' | addr (BE u32) | len | data | checksum | 0x06
  const resp = await link.recv(8 + length, CALIB_TIMEOUT);
  if (resp[0] !== 0x57) throw new Error(`Expected 'W' (0x57), got ${hex2(resp[0])}`);
  const respAddr = new DataView(resp.buffer).getUint32(1, false);
  const respLen = resp[5];
  if (respAddr !== addr || respLen !== length) {
    throw new Error(`Address/length mismatch: expected ${hex8(addr)}/${length}, got ${hex8(respAddr)}/${respLen}`);
  }
  if (resp[resp.length - 1] !== ACK) throw new Error('Missing ACK after data block');
  const cksum = sum(resp.subarray(1, resp.length - 2)) & 0xFF;
  if (cksum !== resp[resp.length - 2]) {
    throw new Error(`Checksum mismatch at ${hex8(addr)}: got ${hex2(cksum)}, expected ${hex2(resp[resp.length - 2])}`);
  }
  return resp.slice(6, 6 + length);
}

function download(name, data) {
  const url = URL.createObjectURL(new Blob([data], { type: 'application/octet-stream' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function backup() {
  await runJob('calib-cancel', async () => {
    const progress = $('calib-progress');
    const status = $('calib-status');
    progress.value = 0;
    status.textContent = '';

    const link = await openLink(CALIB_BAUD);
    if (!link) return;
    const regions = {};
    try {
      log('Entering programming mode...');
      await link.send(ascii('PROGRAM'));
      if (!equalBytes(await link.recv(3, CALIB_TIMEOUT), [0x51, 0x58, ACK])) {
        log('Failed to start programming mode!', 'error');
        return;
      }
      log('Programming mode acknowledged.', 'ok');

      // Verify we are talking to the expected radio before trusting any data.
      await link.send(new Uint8Array([0x02]));
      const idbuf = await link.recv(16, CALIB_TIMEOUT);
      const deviceId = new Uint8Array([...idbuf.subarray(0, 8), ...idbuf.subarray(9)]);
      if (!equalBytes(deviceId, EXPECTED_DEVICE_ID)) {
        log(`Device ID mismatch, aborting. Got ${JSON.stringify(String.fromCharCode(...deviceId))}`, 'error');
        return;
      }
      log('Device ID verified.', 'ok');

      const total = READ_REGIONS.reduce((a, [, size]) => a + size, 0);
      let done = 0;
      let lastUi = 0;
      for (const [base, size, name] of READ_REGIONS) {
        log(`Reading ${name} region ${hex8(base)} (${size} bytes)...`);
        const buf = new Uint8Array(size);
        for (let off = 0; off < size;) {
          if (state.cancel) throw new Cancelled();
          const n = Math.min(READ_CHUNK, size - off);
          buf.set(await calibReadBlock(link, base + off, n), off);
          off += n;
          done += n;

          const now = performance.now();
          if (now - lastUi >= 100 || done === total) {
            lastUi = now;
            progress.value = done / total;
            status.textContent = `${(done / total * 100).toFixed(1)}%  ${name}: ${off}/${size} bytes`;
          }
        }
        regions[name] = buf;
      }

      await link.send(ascii('END'));
      const r = await link.tryRecv(1, CALIB_TIMEOUT);
      if (!r || r[0] !== ACK) log('Unexpected response ending session.', 'warn');
    } catch (e) {
      if (e instanceof Cancelled) log('Backup cancelled by user.', 'warn');
      else log(`Backup failed: ${e.message}`, 'error');
      return;
    } finally {
      await link.close();
    }

    // Download one file per region.
    const prefix = $('calib-prefix').value.trim() || 'calibration';
    for (const [, , name] of READ_REGIONS) {
      const file = `${prefix}-${name}.bin`;
      download(file, regions[name]);
      log(`Saved ${file}`, 'ok');
    }
    status.textContent = `Backup complete, ${READ_REGIONS.length} file(s) saved.`;
    log('Calibration backup complete.', 'ok');
  });
}

// ----------------------------------------------------------------------------
// Calibration restore
// ----------------------------------------------------------------------------
// Sends one 32-byte write packet, retrying on a checksum NAK.
async function restoreWrite(link, address, chunk) {
  // 0x01 | addr (LE u32) | 32 data bytes | checksum (LE u16) | 0x06
  const packet = new Uint8Array(1 + 4 + CHUNK + 2 + 1);
  const view = new DataView(packet.buffer);
  packet[0] = 0x01;
  view.setUint32(1, address, true);
  packet.set(chunk, 5);
  view.setUint16(5 + CHUNK, sum(packet.subarray(1, 5 + CHUNK)) & 0xFFFF, true);
  packet[packet.length - 1] = ACK;

  for (let attempt = 1; attempt <= RESTORE_RETRIES + 1; attempt++) {
    await link.send(packet);
    const ack = await link.tryRecv(1, RESTORE_TIMEOUT);
    if (!ack) throw new Error(`No reply writing ${hex8(address)}`);
    if (ack[0] === ACK) return;
    if (ack[0] !== NAK) throw new Error(`Unexpected reply ${hex2(ack[0])} writing ${hex8(address)}`);
    log(`Checksum NAK at ${hex8(address)} (attempt ${attempt}).`, 'warn');
  }
  throw new Error(`Write to ${hex8(address)} failed after ${RESTORE_RETRIES + 1} attempts`);
}

async function restore() {
  const blobs = { ...state.restore };
  const ok = await confirmDialog(
    `This will OVERWRITE the calibration on:\n\n` +
    `    Device:       ${describePort(state.port)}\n` +
    READ_REGIONS.map(([, , name]) => `    ${(name[0].toUpperCase() + name.slice(1) + ':').padEnd(14)}${blobs[name].name}\n`).join('') + '\n' +
    `Only restore a backup taken from this same radio.\n` +
    `The radio must be in update mode (hold PTT+PF2 while powering on). ` +
    `Keep the cable connected until it finishes; it cannot be cancelled once started.`,
    'Confirm restore', 'Restore');
  if (!ok) return;

  await runJob(null, async () => {
    const progress = $('calib-progress');
    const status = $('calib-status');
    progress.value = 0;
    status.textContent = '';
    log(`Starting calibration restore at ${RESTORE_BAUD} baud...`);

    const link = await openLink(RESTORE_BAUD);
    if (!link) return;
    let writing = false;    // true once the radio's flash may have been touched
    try {
      log('Entering programming mode...');
      await link.send(ascii('PROGRAM'));
      const first = await link.tryRecv(1, RESTORE_TIMEOUT);
      if (first && first[0] === 0x51) {   // 'Q': start of the normal-mode reply
        log('Radio is not in update mode! Power it off, hold PTT+PF2 while powering on, then try again.', 'error');
        return;
      }
      if (!first || first[0] !== ACK) {
        log(`Failed to start programming mode (${first ? `got ${hex2(first[0])}` : 'no reply'})!`, 'error');
        return;
      }
      log('Programming mode acknowledged.', 'ok');

      // Pad each region to the bootloader's flush unit.
      const regions = READ_REGIONS.map(([base, , name]) => {
        const src = blobs[name].data;
        const data = new Uint8Array(Math.ceil(src.length / RESTORE_FLUSH_UNIT) * RESTORE_FLUSH_UNIT).fill(0xFF);
        data.set(src);
        return { base, data, name };
      });
      const total = regions.reduce((a, r) => a + r.data.length, 0);

      const start = performance.now();
      let done = 0;
      writing = true;
      for (const { base, data, name } of regions) {
        log(`Writing ${name} region ${hex8(base)} (${data.length} bytes)...`);
        for (let offset = 0; offset < data.length; offset += CHUNK) {
          await restoreWrite(link, base + offset, data.subarray(offset, offset + CHUNK));
          done += CHUNK;
          progress.value = done / total;
          status.textContent = `${(done / total * 100).toFixed(1)}% (${done}/${total})  ${name}: ${hex8(base + offset)}`;
        }
        await restoreWrite(link, ((base & RESTORE_BLOCK_MASK) >>> 0) + RESTORE_MARKER_OFFSET, RESTORE_MARKER);
        log(`Marked ${name} bank valid.`, 'ok');
      }

      // Leave update mode; this is also what commits the last block.
      await link.send(new Uint8Array([0x18]));
      const ack = await link.tryRecv(1, RESTORE_TIMEOUT);
      if (!ack || ack[0] !== ACK) {
        throw new Error(`No ACK leaving programming mode${ack ? ` (got ${hex2(ack[0])})` : ''}`);
      }
      writing = false;

      const elapsed = (performance.now() - start) / 1000;
      status.textContent = 'Restore complete. Power-cycle the radio.';
      log(`Calibration restore complete! Wrote ${total} bytes in ${fmtEta(elapsed)}. Power-cycle the radio.`, 'ok');
    } catch (e) {
      log(`Restore failed: ${e.message}`, 'error');
    } finally {
      if (writing) {
        log('The restore did not finish, so the calibration may be only partly written. ' +
          'Put the radio back in update mode and run the restore again.', 'error');
        status.textContent = 'Restore incomplete - run it again.';
      }
      await link.close();
    }
  });
}

// ----------------------------------------------------------------------------
// License install
// ----------------------------------------------------------------------------
async function installLicense() {
  const lic = state.license;
  await runJob('lic-cancel', async () => {
    const progress = $('lic-progress');
    const status = $('lic-status');
    progress.value = 0;
    status.textContent = '';

    const link = await openLink(LICENSE_BAUD);
    if (!link) return;
    try {
      log('Entering programming mode...');
      await link.send(ascii('PROGRAM'));
      if (!equalBytes(await link.tryRecv(3, LICENSE_TIMEOUT), [0x51, 0x58, ACK])) {
        log('Failed to start programming mode!', 'error');
        return;
      }
      log('Programming mode acknowledged.', 'ok');

      log('Writing license...');
      const total = lic.data.length;
      const start = performance.now();
      for (let offset = 0; offset < total;) {
        if (state.cancel) {
          log('License install cancelled by user.', 'warn');
          return;
        }
        const chunk = Math.min(total - offset, LICENSE_CHUNK);
        const address = LICENSE_ADDRESS + offset;

        // 'W' | addr (BE u32) | len | data | checksum | 0x06
        const packet = new Uint8Array(1 + 4 + 1 + chunk + 2);
        packet[0] = 0x57;
        new DataView(packet.buffer).setUint32(1, address, false);
        packet[5] = chunk;
        packet.set(lic.data.subarray(offset, offset + chunk), 6);
        packet[6 + chunk] = sum(packet.subarray(1, 6 + chunk)) & 0xFF;
        packet[7 + chunk] = ACK;

        await link.send(packet);
        const ack = await link.tryRecv(1, LICENSE_TIMEOUT);
        if (!ack || ack[0] !== ACK) {
          log(`Failed to write license at ${hex8(address)}!`, 'error');
          return;
        }

        offset += chunk;
        progress.value = offset / total;
        status.textContent = `${(offset / total * 100).toFixed(1)}% (${offset}/${total})`;
      }

      await link.send(ascii('END'));

      const elapsed = (performance.now() - start) / 1000;
      status.textContent = 'Complete';
      log(`License install complete! Wrote ${total} bytes in ${fmtEta(elapsed)}.`, 'ok');
    } catch (e) {
      if (e instanceof Cancelled) log('License install cancelled by user.', 'warn');
      else log(`License install failed: ${e.message}`, 'error');
    } finally {
      await link.close();
    }
  });
}

// ----------------------------------------------------------------------------
// Wiring
// ----------------------------------------------------------------------------
// Tab bar: click or arrow keys switch panes.
function initTabs() {
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const select = (tab) => {
    for (const t of tabs) {
      const on = t === tab;
      t.setAttribute('aria-selected', on);
      t.tabIndex = on ? 0 : -1;
      $(t.getAttribute('aria-controls')).hidden = !on;
    }
  };
  tabs.forEach((tab, i) => {
    tab.addEventListener('click', () => select(tab));
    tab.addEventListener('keydown', (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      const next = tabs[(i + step + tabs.length) % tabs.length];
      select(next);
      next.focus();
    });
  });
}

async function init() {
  initTabs();
  $('log-clear').addEventListener('click', () => { $('log').textContent = ''; });

  if (!('serial' in navigator) && !useUsb) {
    $('unsupported').hidden = false;
    $('port-button').disabled = true;
    $('port-select').disabled = true;
    log('Web Serial is not available. Use Chrome or Edge over https or localhost.', 'error');
    return;
  }

  $('port-button').addEventListener('click', selectPort);
  $('port-select').addEventListener('change', (e) => {
    const port = ports[Number(e.target.value)];
    setPort(port || null);
    if (port) log(`Selected ${describePort(port)}.`);
  });
  $('fw-file').addEventListener('change', onFirmwareSelected);
  $('lic-file').addEventListener('change', onLicenseSelected);
  for (const [region, id] of Object.entries(RESTORE_INPUTS)) {
    $(`${id}-file`).addEventListener('change', () => onRestoreSelected(region));
  }
  $('rst-button').addEventListener('click', restore);
  $('fw-button').addEventListener('click', flash);
  $('calib-button').addEventListener('click', backup);
  $('lic-button').addEventListener('click', installLicense);
  for (const id of ['fw-cancel', 'calib-cancel', 'lic-cancel']) {
    $(id).addEventListener('click', () => { state.cancel = true; });
  }

  // Granted ports come and go as cables are plugged in and out.
  const events = useUsb ? navigator.usb : navigator.serial;
  events.addEventListener('connect', () => refreshPorts());
  events.addEventListener('disconnect', (e) => {
    const gone = useUsb ? usbPorts.get(e.device) : e.target;
    if (gone && gone === state.port) log('Serial port disconnected.', 'warn');
    if (useUsb) usbPorts.delete(e.device);
    refreshPorts();
  });

  await refreshPorts();
  if (useUsb) log('Using WebUSB (Android). Connect the radio with a USB-C OTG cable.');
  log('Ready. Select a serial port, then flash firmware or back up calibration.');
  updateControls();
}

init();
