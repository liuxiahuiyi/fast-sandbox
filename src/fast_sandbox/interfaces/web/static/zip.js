"use strict";
// A minimal zip writer (store method, UTF-8 names), so folder upload needs no library.

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});

function crc32(bytes) {
  let crc = 0xffffffff;
  for (const byte of bytes) crc = CRC_TABLE[(crc ^ byte) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

function record(size, fields) {
  const bytes = new Uint8Array(size);
  const view = new DataView(bytes.buffer);
  for (const [offset, value, width] of fields) {
    if (width === 2) view.setUint16(offset, value, true);
    else view.setUint32(offset, value, true);
  }
  return bytes;
}

// entries: [{ name: "folder/file", data: Uint8Array }]
function makeZip(entries) {
  const parts = [];
  const central = [];
  let offset = 0;
  for (const { name, data } of entries) {
    const encoded = new TextEncoder().encode(name);
    const crc = crc32(data);
    const common = [[4, 20, 2], [6, 0x800, 2], [8, 0, 2], [14, crc, 4], [18, data.length, 4],
      [22, data.length, 4], [26, encoded.length, 2]];
    const local = record(30, [[0, 0x04034b50, 4], ...common]);
    parts.push(local, encoded, data);
    central.push(record(46, [[0, 0x02014b50, 4], [4, 20, 2], [6, 20, 2], [8, 0x800, 2],
      [16, crc, 4], [20, data.length, 4], [24, data.length, 4], [28, encoded.length, 2],
      [42, offset, 4]]), encoded);
    offset += local.length + encoded.length + data.length;
  }
  const size = central.reduce((total, part) => total + part.length, 0);
  const end = record(22, [[0, 0x06054b50, 4], [8, entries.length, 2], [10, entries.length, 2],
    [12, size, 4], [16, offset, 4]]);
  return new Blob([...parts, ...central, end], { type: "application/zip" });
}
