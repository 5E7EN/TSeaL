#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: 2026 5E7EN <https://github.com/5E7EN>
# SPDX-License-Identifier: AGPL-3.0-or-later
#

"""
Qualcomm EDL (Emergency Download) client.

CLI:
    python3 edl.py --loader prog.bin gpt
    python3 edl.py --loader prog.bin read  <partition> <file>
    python3 edl.py --loader prog.bin write <partition> <file>
    python3 edl.py --loader prog.bin erase <partition>

Library:
    import edl
    fh = edl.connect("prog.bin")

    fh.peek(addr, length)          -> bytes
    fh.poke32(addr, value)         -> bool
    fh.poke_blob(addr, blob)       -> bool

    fh.print_gpt()
    fh.dump_partition("boot", "boot.img")
    fh.flash_partition("boot", "boot.img")
    fh.erase_partition("userdata")

    fh.read_sectors(start, count)  -> bytes
    fh.write_sectors(start, data)  -> bool
    fh.erase_sectors(start, count) -> bool
"""

import binascii
import html
import os
import re
import struct
import sys
import time
import usb.core
import usb.util

try:
    import libusb_package
    BACKEND = libusb_package.get_libusb1_backend()
except ImportError:
    BACKEND = None

VID, PID = 0x05C6, 0x9008
MEMORY_NAME = "eMMC"

SAHARA_HELLO = 0x01
SAHARA_READ_DATA = 0x03
SAHARA_END_IMAGE = 0x04
SAHARA_DONE = 0x05
SAHARA_DONE_RESP = 0x06
SAHARA_READ_DATA_64 = 0x12

AUTH_NAK = (0x21, 0x22, 0x23, 0x25)

MAX_XML = 4096
MAX_PEEK = 0x1000
POKE_ELEMENT = 88
POKE_ACK_IDLE = 12.0
OUT_STALL = 20.0

SECTOR_SIZE = 512
MAX_PAYLOAD = 0x100000


class EdlError(Exception):
    pass

def is_timeout(exc):
    t = getattr(usb.core, "USBTimeoutError", None)
    if t is not None and isinstance(exc, t):
        return True
    return "timeout" in str(exc).lower() or "timed out" in str(exc).lower() \
        or getattr(exc, "errno", None) in (60, 110, 10060)


def _progress(done, total, prefix=''):
    pct = int(100 * done / total) if total else 100
    filled = pct // 2
    bar = '#' * filled + '-' * (50 - filled)
    sys.stdout.write('\r%s [%s] %d%%' % (prefix, bar, pct))
    if done >= total:
        sys.stdout.write('\n')
    sys.stdout.flush()


def _human_size(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


class GPTEntry:
    def __init__(self, name, first_lba, last_lba, type_guid, unique_guid, flags):
        self.name = name
        self.sector = first_lba
        self.sectors = last_lba - first_lba + 1
        self.flags = flags
        self.type_guid = type_guid
        self.unique_guid = unique_guid


def parse_gpt(data, sector_size=SECTOR_SIZE):
    hdr = sector_size
    if data[hdr:hdr + 8] != b'EFI PART':
        raise EdlError("invalid GPT signature")
    entry_start = struct.unpack_from('<Q', data, hdr + 72)[0]
    num_entries = struct.unpack_from('<I', data, hdr + 80)[0]
    entry_size = struct.unpack_from('<I', data, hdr + 84)[0]
    base = entry_start * sector_size
    entries = []
    for i in range(num_entries):
        off = base + i * entry_size
        if off + 128 > len(data):
            break
        type_guid = data[off:off + 16]
        if type_guid == b'\x00' * 16:
            break
        unique_guid = data[off + 16:off + 32]
        first_lba, last_lba, flags = struct.unpack_from('<QQQ', data, off + 32)
        name = data[off + 56:off + 56 + 72].decode('utf-16-le').rstrip('\x00')
        entries.append(GPTEntry(name, first_lba, last_lba,
                                type_guid, unique_guid, flags))
    return entries


class Link:
    def __init__(self):
        self.dev = None
        self.ep_in = None
        self.ep_out = None
        self.max_packet = 512
        self.rx = bytearray()

    def open(self):
        dev = usb.core.find(idVendor=VID, idProduct=PID, backend=BACKEND)
        if dev is None:
            raise EdlError("no EDL device 05c6:9008")
        try:
            dev.set_configuration()
        except usb.core.USBError:
            pass  # already set up
        pairs = []
        for interface in dev.get_active_configuration():
            ep_in = ep_out = None
            for ep in interface:
                if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                    continue
                if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN:
                    ep_in = ep
                else:
                    ep_out = ep
            if ep_in is not None and ep_out is not None:
                pairs.append((int(ep_in.bEndpointAddress),
                              int(ep_out.bEndpointAddress),
                              int(ep_in.wMaxPacketSize) or 512))
        if not pairs:
            raise EdlError("no bulk endpoints on the EDL device.")
        self.dev = dev
        self.ep_in, self.ep_out, self.max_packet = pairs[0]

    def close(self):
        if self.dev is not None:
            try:
                usb.util.dispose_resources(self.dev)
            except Exception:
                pass
        self.dev = None
        self.rx.clear()

    def write(self, data, timeout_s=10, zlp=False, stall_s=0.0):
        deadline = time.monotonic() + stall_s
        told = False
        while True:
            try:
                n = self.dev.write(self.ep_out, data, timeout=int(timeout_s * 1000))
                break
            except usb.core.USBError as exc:
                if is_timeout(exc) and stall_s > 0 and time.monotonic() < deadline:
                    if not told:
                        print('write timed out. retrying for up to %.0fs' % stall_s)
                        told = True
                    time.sleep(0.5)
                    continue
                raise EdlError("usb write failed (%s)"
                               % exc) from exc
        if n != len(data):
            raise EdlError("short write: %d of %d bytes" % (n, len(data)))
        if zlp and len(data) % self.max_packet == 0:
            self.dev.write(self.ep_out, b"", timeout=int(timeout_s * 1000))

    def read(self, timeout_s):
        size = 4 * self.max_packet
        try:
            data = bytes(self.dev.read(self.ep_in, size,
                                       timeout=max(1, int(timeout_s * 1000))))
        except usb.core.USBError as exc:
            if is_timeout(exc):
                return b""
            raise EdlError("usb read failed (%s)"
                           % exc) from exc
        return data

    def fill(self, n, timeout_s):
        deadline = time.monotonic() + timeout_s
        while len(self.rx) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self.rx += self.read(min(left, 1.0))
        return True

    def take(self, n):
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def drain(self, idle_s=0.3):
        junk = bytes(self.rx)
        self.rx.clear()
        while True:
            chunk = self.read(idle_s)
            if not chunk:
                break
            junk += chunk
        return junk

def sahara_packet(link, timeout_s):
    if not link.fill(8, timeout_s):
        raise EdlError("timed out waiting for sahara.")
    cmd, length = struct.unpack("<II", bytes(link.rx[:8]))
    if not 8 <= length <= 0x10000:
        raise EdlError("bad sahara packet cmd=0x%X len=%d" % (cmd, length))
    if not link.fill(length, timeout_s):
        raise EdlError("timed out reading sahara body.")
    return cmd, link.take(length)[8:]


def auth_fail(sent, total, where):
    return EdlError(
        "sahara rejected the programmer at %s (%d/%d bytes sent)"
        % (where, sent, total))


def sahara_upload(link, path):
    with open(path, "rb") as fh:
        loader = fh.read()
    cmd, body = sahara_packet(link, 5)
    if cmd != SAHARA_HELLO:
        raise EdlError("expected sahara hello, got cmd 0x%X" % cmd)
    version = struct.unpack("<I", body[:4])[0]
    if link.rx:
        link.drain(0.3)
    link.write(struct.pack("<IIIIII6I", 0x02, 48, 2, 1, 0, 0, 0, 0, 0, 0, 0, 0))

    sent = 0
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            cmd, body = sahara_packet(link, 10)
        except EdlError:
            if sent > 0:
                raise auth_fail(sent, len(loader), "mid-transfer") from None
            raise
        if cmd in (SAHARA_READ_DATA, SAHARA_READ_DATA_64):
            if cmd == SAHARA_READ_DATA:
                _image, offset, length = struct.unpack("<III", body[:12])
            else:
                _image, offset, length = struct.unpack("<QQQ", body[:24])
            if offset + length > len(loader):
                raise EdlError("device asked past the end of the loader.")
            link.write(loader[offset:offset + length], timeout_s=15)
            sent += length
        elif cmd == SAHARA_END_IMAGE:
            _image, status = struct.unpack("<II", body[:8])
            if status != 0:
                if status in AUTH_NAK:
                    raise auth_fail(sent, len(loader), "end-image 0x%X" % status)
                raise EdlError("programmer rejected, status 0x%X. "
                               "Power-cycle back into EDL." % status)
            link.write(struct.pack("<II", SAHARA_DONE, 8))
            cmd, _ = sahara_packet(link, 8)
            if cmd != SAHARA_DONE_RESP:
                raise EdlError("expected done-response, got cmd 0x%X" % cmd)
            print('loader upload finished')
            return
        else:
            raise EdlError("unexpected sahara cmd 0x%X" % cmd)
    raise EdlError("timed out during sahara upload.")


ATTR_RE = re.compile(r'([A-Za-z_][\w.-]*)\s*=\s*"([^"]*)"')
HEX_LINE = re.compile(r"^(?:0x[0-9a-fA-F]{2}[\s,]+)*0x[0-9a-fA-F]{2}[\s,]*$")


class Response:
    def __init__(self, ack, attrs, logs, raw):
        self.ack = ack
        self.attrs = attrs
        self.logs = logs
        self.raw = raw


class Firehose:
    def __init__(self, link):
        self.link = link
        self.max_xml = MAX_XML
        self.sector_size = SECTOR_SIZE
        self.max_payload = MAX_PAYLOAD

    def send(self, element):
        doc = '<?xml version="1.0" encoding="UTF-8" ?><data>%s</data>' % element
        if len(doc) > self.max_xml:
            raise EdlError("%d-byte document over the %d-byte budget"
                           % (len(doc), self.max_xml))
        self.link.write(doc.encode(), zlp=True, stall_s=OUT_STALL)

    def next_document(self, timeout_s):
        deadline = time.monotonic() + timeout_s
        while True:
            end = self.link.rx.find(b"</data>")
            if end >= 0:
                return self.link.take(end + 6)
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.link.rx += self.link.read(min(left, 1.0))

    def response(self, timeout_s=10, what="command"):
        logs = []
        raw = ""
        deadline = time.monotonic() + timeout_s
        while True:
            doc = self.next_document(max(0.0, deadline - time.monotonic()))
            if doc is None:
                raise EdlError("no reply to %s within %.0fs" % (what, timeout_s))
            text = doc.decode("utf-8", errors="replace")
            raw += text
            for value in re.findall(r'<log\b[^>]*\bvalue\s*=\s*"([^"]*)"', text):
                logs.append(html.unescape(value))
            m = re.search(r"<response\b([^>]*)/?>", text)
            if m:
                attrs = dict(ATTR_RE.findall(m.group(1)))
                return Response(attrs.get("value", "").upper() == "ACK",
                                 attrs, logs, raw)

    def command(self, element, timeout_s=10, what=""):
        self.send(element)
        return self.response(timeout_s, what or element.split()[0].lstrip("<"))

    def responses(self, count, what="batch"):
        out = []
        hard = time.monotonic() + max(60.0, 10.0 * count)
        while len(out) < count:
            left = hard - time.monotonic()
            if left <= 0:
                raise EdlError("%s: only %d/%d acks arrived" % (what, len(out), count))
            r = self.response(timeout_s=min(POKE_ACK_IDLE, left),
                              what="%s ack %d/%d" % (what, len(out) + 1, count))
            out.append(r)
            if not r.ack:
                break
        return out

    def ping(self):
        try:
            self.link.drain(0.3)
            return self.command("<nop />", timeout_s=3, what="nop").ack
        except (EdlError, usb.core.USBError):
            return False

    def configure(self):
        self.link.drain(0.5)
        r = self.command(
            '<configure MemoryName="%s" ZLPAwareHost="1" SkipStorageInit="0" '
            'MaxPayloadSizeToTargetInBytes="1048576" '
            'MaxPayloadSizeFromTargetInBytes="1048576" '
            'MaxXMLSizeInBytes="%d" MemoryTool="1" verbose="0" />'
            % (MEMORY_NAME, self.max_xml), what="configure")
        supported = r.attrs.get("MaxPayloadSizeToTargetInBytesSupported") \
            or r.attrs.get("MaxPayloadSizeToTargetInBytes")
        if not r.ack and supported:
            self.max_xml = min(self.max_xml, int(supported))
            self.link.drain(0.5)
            r = self.command(
                '<configure MemoryName="%s" ZLPAwareHost="1" '
                'SkipStorageInit="0" MaxPayloadSizeToTargetInBytes="1048576" '
                'MaxPayloadSizeFromTargetInBytes="1048576" '
                'MaxXMLSizeInBytes="%d" MemoryTool="1" verbose="0" />'
                % (MEMORY_NAME, self.max_xml), what="configure")
        if not r.ack:
            print("[-] configure nak: " + "; ".join(r.logs[-3:]))
        payload = r.attrs.get("MaxPayloadSizeToTargetInBytes")
        if payload:
            self.max_payload = int(payload)
        return r.ack

    def parse_memory(self, text, want):
        got = bytearray()
        for m in re.finditer(r"<log\b[^>]*\bvalue\s*=\s*['\"]([^'\"]*)['\"]",
                             text, re.IGNORECASE | re.DOTALL):
            t = m.group(1).strip()
            if HEX_LINE.match(t):
                got.extend(int(tok, 16) for tok in re.findall(r"0x([0-9a-fA-F]{2})", t))
            if len(got) >= want:
                return bytes(got[:want])
        return None

    def peek(self, address, length, timeout_s=15):
        if length <= 0 or length > MAX_PEEK:
            raise ValueError("peek length must be 1..0x%X" % MAX_PEEK)
        self.send('<peek address64="0x%016x" SizeInBytes="0x%x" />' % (address, length))
        try:
            raw = self.response(timeout_s, "peek 0x%X" % address).raw
        except EdlError:
            raw = ""
        return self.parse_memory(raw, length)

    def peek32(self, address):
        data = self.peek(address, 4)
        return None if data is None else struct.unpack("<I", data)[0]

    def poke8(self, address, data8):
        val = int.from_bytes(data8, "little")
        r = self.command('<poke address64="0x%016x" SizeInBytes="0x8" '
                         'value="0x%x" />' % (address, val),
                         what="poke 0x%X" % address)
        return r.ack

    def poke32(self, address, value):
        cur = self.peek(address, 8)
        word = struct.pack("<I", value)
        if cur is None:
            return self.poke8(address, word + b"\x00" * 4)
        return self.poke8(address, word + cur[4:8])

    # send it in chunks
    def poke_blob(self, address, blob, label="poke"):
        if address % 8:
            raise EdlError("poke_blob base 0x%X is not 8-aligned" % address)
        blob = bytes(blob)
        if len(blob) % 8:
            blob += b"\x00" * (8 - len(blob) % 8)
        per_doc = max(1, (self.max_xml - 256) // POKE_ELEMENT)
        total_docs = (len(blob) // 8 + per_doc - 1) // per_doc
        done = 0
        for i in range(total_docs):
            elems = []
            for _ in range(per_doc):
                if done >= len(blob):
                    break
                val = int.from_bytes(blob[done:done + 8], "little")
                elems.append('<poke address64="0x%016x" SizeInBytes="0x8" '
                             'value="0x%x" />' % (address + done, val))
                done += 8
            self.link.drain(0.3)
            self.send("".join(elems))
            rs = self.responses(len(elems), what="%s doc %d/%d" % (label, i + 1, total_docs))
            if any(not r.ack for r in rs):
                print("[-] %s: nak in document %d" % (label, i + 1))
                return False
        return True

    def verify_blob(self, address, blob, label="blob"):
        for off in range(0, len(blob), 0x100):
            chunk = blob[off:off + 0x100]
            got = self.peek(address + off, len(chunk))
            if got != chunk:
                print("[-] %s readback mismatch at +0x%X" % (label, off))
                return False
        return True

    # ------------------------------------------------------------------
    # Sector-level I/O
    # ------------------------------------------------------------------

    def _raw_read(self, size, timeout_s):
        try:
            return bytes(self.link.dev.read(
                self.link.ep_in, size,
                timeout=max(1, int(timeout_s * 1000))))
        except usb.core.USBError as exc:
            if is_timeout(exc):
                return b""
            raise EdlError("usb read failed (%s)" % exc) from exc

    def read_sectors(self, start_sector, num_sectors, lun=0):
        total = self.sector_size * num_sectors
        self.link.drain(0.3)
        self.send('<read SECTOR_SIZE_IN_BYTES="%d" num_partition_sectors="%d" '
                  'physical_partition_number="%d" start_sector="%d" />'
                  % (self.sector_size, num_sectors, lun, start_sector))
        buf = bytearray()
        deadline = time.monotonic() + max(30, total / 100000)
        while len(buf) < total:
            left = deadline - time.monotonic()
            if left <= 0:
                raise EdlError("read timed out at %d/%d bytes" % (len(buf), total))
            chunk = self._raw_read(self.max_payload, min(5.0, left))
            if chunk:
                buf += chunk
        if len(buf) > total:
            self.link.rx += buf[total:]
            buf = buf[:total]
        r = self.response(timeout_s=10, what="read sectors")
        if not r.ack:
            raise EdlError("read sectors NAK: " + "; ".join(r.logs[-3:]))
        return bytes(buf)

    def write_sectors(self, start_sector, data, lun=0):
        num_sectors = (len(data) + self.sector_size - 1) // self.sector_size
        pad = num_sectors * self.sector_size - len(data)
        if pad:
            data = data + b'\x00' * pad
        self.link.drain(0.3)
        r = self.command(
            '<program SECTOR_SIZE_IN_BYTES="%d" num_partition_sectors="%d" '
            'physical_partition_number="%d" start_sector="%d" />'
            % (self.sector_size, num_sectors, lun, start_sector),
            timeout_s=10, what="program")
        if not r.ack:
            raise EdlError("program NAK: " + "; ".join(r.logs[-3:]))
        total = len(data)
        pos = 0
        while pos < total:
            end = min(pos + self.max_payload, total)
            self.link.write(data[pos:end], timeout_s=60)
            pos = end
        self.link.write(b'', timeout_s=10)
        time.sleep(0.2)
        r = self.response(timeout_s=30, what="program data")
        if not r.ack:
            raise EdlError("program data NAK: " + "; ".join(r.logs[-3:]))
        return True

    def erase_sectors(self, start_sector, num_sectors, lun=0):
        self.link.drain(0.3)
        r = self.command(
            '<program SECTOR_SIZE_IN_BYTES="%d" num_partition_sectors="%d" '
            'physical_partition_number="%d" start_sector="%d" />'
            % (self.sector_size, num_sectors, lun, start_sector),
            timeout_s=10, what="erase")
        if not r.ack:
            raise EdlError("erase NAK: " + "; ".join(r.logs[-3:]))
        empty = b'\x00' * self.max_payload
        total = self.sector_size * num_sectors
        pos = 0
        while pos < total:
            chunk = min(self.max_payload, total - pos)
            self.link.write(empty[:chunk], timeout_s=60)
            pos += chunk
        self.link.write(b'', timeout_s=10)
        time.sleep(0.2)
        r = self.response(timeout_s=30, what="erase data")
        if not r.ack:
            raise EdlError("erase data NAK: " + "; ".join(r.logs[-3:]))
        return True

    # ------------------------------------------------------------------
    # GPT / partition helpers
    # ------------------------------------------------------------------

    def read_gpt(self, lun=0):
        gpt_sectors = 0x4000 // self.sector_size
        data = self.read_sectors(0, gpt_sectors, lun)
        return parse_gpt(data, self.sector_size)

    def print_gpt(self, lun=0):
        entries = self.read_gpt(lun)
        print("\nGPT Partition Table:")
        print("-" * 70)
        for p in entries:
            print("  %-20s  start=%-8d  sectors=%-8d  (%s)"
                  % (p.name, p.sector, p.sectors,
                     _human_size(p.sectors * self.sector_size)))
        print()
        return entries

    def _find_partition(self, name, lun=0):
        for entry in self.read_gpt(lun):
            if entry.name == name:
                return entry
        raise EdlError("partition '%s' not found" % name)

    def dump_partition(self, name, filename, lun=0):
        part = self._find_partition(name, lun)
        total = part.sectors * self.sector_size
        self.link.drain(0.3)
        self.send('<read SECTOR_SIZE_IN_BYTES="%d" num_partition_sectors="%d" '
                  'physical_partition_number="%d" start_sector="%d" />'
                  % (self.sector_size, part.sectors, lun, part.sector))
        written = 0
        with open(filename, 'wb') as f:
            deadline = time.monotonic() + max(60, total / 100000)
            while written < total:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise EdlError("dump timed out at %d/%d bytes"
                                   % (written, total))
                chunk = self._raw_read(self.max_payload, min(5.0, left))
                if not chunk:
                    continue
                need = total - written
                if len(chunk) > need:
                    self.link.rx += chunk[need:]
                    chunk = chunk[:need]
                f.write(chunk)
                written += len(chunk)
                _progress(written, total, name)
        r = self.response(timeout_s=10, what="dump")
        if not r.ack:
            raise EdlError("dump NAK: " + "; ".join(r.logs[-3:]))
        print("dumped %s (%s) to %s" % (name, _human_size(total), filename))
        return True

    def flash_partition(self, name, filename, lun=0):
        part = self._find_partition(name, lun)
        file_size = os.path.getsize(filename)
        num_sectors = (file_size + self.sector_size - 1) // self.sector_size
        if num_sectors > part.sectors:
            raise EdlError("%s has %d sectors but partition '%s' has %d"
                           % (filename, num_sectors, name, part.sectors))
        self.link.drain(0.3)
        r = self.command(
            '<program SECTOR_SIZE_IN_BYTES="%d" num_partition_sectors="%d" '
            'physical_partition_number="%d" start_sector="%d" />'
            % (self.sector_size, num_sectors, lun, part.sector),
            timeout_s=10, what="flash")
        if not r.ack:
            raise EdlError("flash NAK: " + "; ".join(r.logs[-3:]))
        total = num_sectors * self.sector_size
        sent = 0
        with open(filename, 'rb') as f:
            while sent < total:
                chunk = f.read(min(self.max_payload, total - sent))
                if not chunk:
                    chunk = b'\x00' * min(self.max_payload, total - sent)
                if len(chunk) % self.sector_size:
                    chunk += b'\x00' * (self.sector_size
                                        - len(chunk) % self.sector_size)
                self.link.write(chunk, timeout_s=60)
                sent += len(chunk)
                _progress(sent, total, name)
        self.link.write(b'', timeout_s=10)
        time.sleep(0.2)
        r = self.response(timeout_s=30, what="flash data")
        if not r.ack:
            raise EdlError("flash data NAK: " + "; ".join(r.logs[-3:]))
        print("flashed %s to %s (%s)" % (filename, name, _human_size(file_size)))
        return True

    def erase_partition(self, name, lun=0):
        part = self._find_partition(name, lun)
        total = part.sectors * self.sector_size
        print("erasing %s (%s)" % (name, _human_size(total)))
        self.link.drain(0.3)
        r = self.command(
            '<program SECTOR_SIZE_IN_BYTES="%d" num_partition_sectors="%d" '
            'physical_partition_number="%d" start_sector="%d" />'
            % (self.sector_size, part.sectors, lun, part.sector),
            timeout_s=10, what="erase")
        if not r.ack:
            raise EdlError("erase NAK: " + "; ".join(r.logs[-3:]))
        empty = b'\x00' * self.max_payload
        pos = 0
        while pos < total:
            chunk = min(self.max_payload, total - pos)
            self.link.write(empty[:chunk], timeout_s=60)
            pos += chunk
            _progress(pos, total, name)
        self.link.write(b'', timeout_s=10)
        time.sleep(0.2)
        r = self.response(timeout_s=30, what="erase data")
        if not r.ack:
            raise EdlError("erase data NAK: " + "; ".join(r.logs[-3:]))
        print("erased %s" % name)
        return True


def connect(loader_path):
    link = Link()
    try:
        link.open()
    except EdlError as exc:
        raise SystemExit("[-] %s" % exc)
    fh = Firehose(link)
    if link.fill(8, 1.0) and link.rx[:4] == (1).to_bytes(4, "little"):
        sahara_upload(link, loader_path)
        for _ in range(10):
            time.sleep(0.3)
            if fh.ping():
                break
        if not fh.configure():
            raise SystemExit("[-] configure was not acked")
    else:
        if not fh.ping():
            raise SystemExit("[-] device is in neither sahara nor firehose")
        print('loader replied')
    return fh


def main():
    import argparse

    p = argparse.ArgumentParser(
        description="Qualcomm EDL (9008) firehose client")
    p.add_argument("--loader", required=True,
                   help="firehose programmer binary")
    p.add_argument("--lun", type=int, default=0,
                   help="physical partition number (default: 0)")

    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("gpt", help="print GPT partition table")

    rp = sub.add_parser("read", help="read partition to file")
    rp.add_argument("partition")
    rp.add_argument("filename")

    wp = sub.add_parser("write", help="write file to partition")
    wp.add_argument("partition")
    wp.add_argument("filename")

    ep = sub.add_parser("erase", help="erase (zero-fill) a partition")
    ep.add_argument("partition")

    sub.add_parser("reset", help="reset the device")

    args = p.parse_args()
    if not args.cmd:
        p.print_help()
        sys.exit(1)

    fh = connect(args.loader)

    if args.cmd == "gpt":
        fh.print_gpt(args.lun)
    elif args.cmd == "read":
        fh.dump_partition(args.partition, args.filename, args.lun)
    elif args.cmd == "write":
        fh.flash_partition(args.partition, args.filename, args.lun)
    elif args.cmd == "erase":
        fh.erase_partition(args.partition, args.lun)
    elif args.cmd == "reset":
        fh.command('<power value="reset" />', timeout_s=5, what="reset")
        print("reset sent")
        os._exit(0)


if __name__ == "__main__":
    main()
