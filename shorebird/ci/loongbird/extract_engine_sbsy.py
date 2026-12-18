#!/usr/bin/env python3
"""Extract an SBSY v1 (`image = "engine"`) symbol index from an unstripped Flutter engine binary.

Supports:
  - ELF 32-bit / 64-bit little-endian shared libraries (Android, OHOS, Linux)
    via `.symtab` (`STT_FUNC`, non-zero size, image-relative virtual addresses).
  - Mach-O 64-bit single-arch and FAT/universal binaries & dSYMs (iOS, macOS)
    via `LC_SYMTAB` in executable `__TEXT` sections shifted by `-__TEXT.vmaddr`.
  - Microsoft PDB 7.00 (MSF) debug symbol files (Windows x64 / ARM64)
    via DBI module `S_*PROC32` records merged with `SymRecordStream` `S_PUB32`
    public symbols in executable PE sections (image-relative RVAs).

Optionally batch-demangles C++ / Rust symbols via `llvm-cxxfilt` or `c++filt`
when available, compresses the output as deterministic gzip (`.sbsy.gz`), and
runs a strict binary self-check verifying magic, version, monotonicity, non-zero
ranges, minimum symbol count, and O(log N) binary-search hit on sampled symbols.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

SBSY_MAGIC = b'SBSY'
SBSY_VERSION = 1
SBSY_HEADER_SIZE = 20
SBSY_RANGE_SIZE = 16
MAX_UINT32 = 0xFFFFFFFF

# ELF constants
ELF_MAGIC = b'\x7fELF'
ELFCLASS32 = 1
ELFCLASS64 = 2
ELFDATA2LSB = 1
SHT_SYMTAB = 2
SHN_UNDEF = 0
STT_FUNC = 2

# Mach-O constants
MH_MAGIC_64 = 0xFEEDFACF
FAT_MAGIC = 0xCAFEBABE
FAT_CIGAM = 0xBEBAFECA
FAT_MAGIC_64 = 0xCAFEBABF
FAT_CIGAM_64 = 0xBFBAFECA
LC_SYMTAB = 0x2
LC_SEGMENT_64 = 0x19
CPU_TYPE_X86_64 = 0x01000007
CPU_TYPE_ARM64 = 0x0100000C
MACHO_EXEC_SECTION_FLAGS = 0x80000400  # S_ATTR_PURE_INSTRUCTIONS | S_ATTR_SOME_INSTRUCTIONS
N_STAB = 0xE0
N_TYPE = 0x0E
N_SECT = 0x0E

MACHO_TEMP_LABEL_RE = re.compile(r'^(?:[lL]tmp\d+|_?[lL]tmp\d+|GCC_except_table\d*|_?GCC_except_table\d*)$')

# Microsoft PDB 7.00 (MSF) constants
PDB_MAGIC = b'Microsoft C/C++ MSF 7.00\r\n\x1aDS\x00\x00\x00'
PE_SCN_MEM_EXECUTE = 0x20000000
CV_S_PUB32 = 0x110E
CV_S_LPROC32 = 0x110F
CV_S_GPROC32 = 0x1110
CV_S_LPROC32_ID = 0x1146
CV_S_GPROC32_ID = 0x1147
CV_PROC32_KINDS = (CV_S_LPROC32, CV_S_GPROC32, CV_S_LPROC32_ID, CV_S_GPROC32_ID)


def _read_cstr(buf: bytes, offset: int) -> str:
  if offset < 0 or offset >= len(buf):
    return ''
  end = buf.find(b'\x00', offset)
  if end < 0:
    end = len(buf)
  return buf[offset:end].decode('utf-8', errors='replace')


def _extract_elf_ranges(data: bytes) -> list[tuple[int, int, str]]:
  if len(data) < 64 or data[:4] != ELF_MAGIC:
    raise ValueError('Not an ELF binary')
  ei_class = data[4]
  ei_data = data[5]
  if ei_data != ELFDATA2LSB:
    raise ValueError(f'Unsupported ELF endianness: {ei_data}')

  if ei_class == ELFCLASS64:
    e_shoff, = struct.unpack_from('<Q', data, 40)
    e_shentsize, e_shnum = struct.unpack_from('<HH', data, 58)
    sym_struct = struct.Struct('<IBBHQQ')  # st_name, st_info, st_other, st_shndx, st_value, st_size
    sh_struct = struct.Struct('<IIQQQQIIQQ')
  elif ei_class == ELFCLASS32:
    e_shoff, = struct.unpack_from('<I', data, 32)
    e_shentsize, e_shnum = struct.unpack_from('<HH', data, 46)
    sym_struct = struct.Struct('<IIIBBH')  # st_name, st_value, st_size, st_info, st_other, st_shndx
    sh_struct = struct.Struct('<IIIIIIIIII')
  else:
    raise ValueError(f'Unsupported ELF class: {ei_class}')

  if e_shoff == 0 or e_shnum == 0:
    raise ValueError('ELF has no section headers')

  sections: list[tuple[int, int, int, int, int]] = []  # (sh_type, sh_offset, sh_size, sh_link, sh_entsize)
  for i in range(e_shnum):
    off = e_shoff + i * e_shentsize
    if off + sh_struct.size > len(data):
      break
    fields = sh_struct.unpack_from(data, off)
    sh_type = fields[1]
    sh_offset = fields[4]
    sh_size = fields[5]
    sh_link = fields[6]
    sh_entsize = fields[9]
    sections.append((sh_type, sh_offset, sh_size, sh_link, sh_entsize))

  symtab = next((s for s in sections if s[0] == SHT_SYMTAB), None)
  if symtab is None:
    raise ValueError('ELF is stripped: missing .symtab section')

  _, sym_off, sym_size, str_idx, sym_entsize = symtab
  if str_idx >= len(sections):
    raise ValueError(f'Invalid .symtab sh_link: {str_idx}')
  _, str_off, str_size, _, _ = sections[str_idx]
  strtab = data[str_off:str_off + str_size]
  entry_size = sym_entsize or sym_struct.size
  if entry_size < sym_struct.size:
    raise ValueError(f'Invalid .symtab entry size: {entry_size}')

  count = sym_size // entry_size
  ranges: list[tuple[int, int, str]] = []
  for i in range(count):
    off = sym_off + i * entry_size
    if off + sym_struct.size > len(data):
      break
    if ei_class == ELFCLASS64:
      st_name, st_info, _, st_shndx, st_value, st_size = sym_struct.unpack_from(data, off)
    else:
      st_name, st_value, st_size, st_info, _, st_shndx = sym_struct.unpack_from(data, off)
    if (st_info & 0x0F) != STT_FUNC:
      continue
    if st_shndx == SHN_UNDEF or st_size == 0 or st_value == 0:
      continue
    if st_value > MAX_UINT32 or st_size > MAX_UINT32:
      continue
    name = _read_cstr(strtab, st_name)
    if not name or name.startswith('$'):
      continue
    ranges.append((st_value, st_size, name))

  return ranges


def _select_macho_slice(data: bytes, arch: str | None) -> memoryview:
  if len(data) < 32:
    raise ValueError('File too small for Mach-O')
  magic_le, = struct.unpack_from('<I', data, 0)
  magic_be, = struct.unpack_from('>I', data, 0)

  if magic_le == MH_MAGIC_64:
    return memoryview(data)

  target_cpu = None
  if arch in ('arm64', 'aarch64'):
    target_cpu = CPU_TYPE_ARM64
  elif arch in ('x64', 'x86_64'):
    target_cpu = CPU_TYPE_X86_64

  if magic_be in (FAT_MAGIC, FAT_MAGIC_64) or magic_le in (FAT_CIGAM, FAT_CIGAM_64):
    is_64 = magic_be == FAT_MAGIC_64 or magic_le == FAT_CIGAM_64
    nfat_arch, = struct.unpack_from('>I', data, 4)
    offset = 8
    first_slice: tuple[int, int] | None = None
    for _ in range(nfat_arch):
      if is_64:
        cputype, _, sl_off, sl_size, _, _ = struct.unpack_from('>IIQQII', data, offset)
        offset += 32
      else:
        cputype, _, sl_off, sl_size, _ = struct.unpack_from('>IIIII', data, offset)
        offset += 20
      if first_slice is None:
        first_slice = (sl_off, sl_size)
      if target_cpu is None or cputype == target_cpu:
        return memoryview(data)[sl_off:sl_off + sl_size]
    if target_cpu is not None:
      raise ValueError(f'Requested arch {arch!r} not found in FAT Mach-O')
    if first_slice is not None:
      return memoryview(data)[first_slice[0]:first_slice[0] + first_slice[1]]

  raise ValueError(f'Unsupported Mach-O magic: 0x{magic_le:08x}')


def _extract_macho_ranges(data: bytes, arch: str | None) -> list[tuple[int, int, str]]:
  view = _select_macho_slice(data, arch)
  buf = view.tobytes() if isinstance(view, memoryview) else view
  magic, _, _, _, ncmds, sizeofcmds, _, _ = struct.unpack_from('<IIIIIIII', buf, 0)
  if magic != MH_MAGIC_64:
    raise ValueError(f'Expected 64-bit little-endian Mach-O slice, got 0x{magic:08x}')

  text_vmaddr = 0
  exec_sections: dict[int, tuple[int, int]] = {}  # 1-based sect index -> (addr, end)
  symtab_cmd: tuple[int, int, int, int] | None = None
  sect_index = 0
  cmd_off = 32
  cmd_end = min(len(buf), 32 + sizeofcmds)

  for _ in range(ncmds):
    if cmd_off + 8 > cmd_end:
      break
    cmd, cmdsize = struct.unpack_from('<II', buf, cmd_off)
    if cmdsize < 8:
      break
    if cmd == LC_SEGMENT_64 and cmd_off + 72 <= cmd_end:
      segname_raw, vmaddr, _, _, _, _, _, nsects, _ = struct.unpack_from('<16sQQQQIIII', buf, cmd_off + 8)
      segname = segname_raw.split(b'\x00', 1)[0].decode('ascii', errors='replace')
      if segname == '__TEXT':
        text_vmaddr = vmaddr
      sec_off = cmd_off + 72
      for _ in range(nsects):
        sect_index += 1
        if sec_off + 80 > cmd_off + cmdsize:
          break
        _, seg_raw, addr, size, _, _, _, _, flags = struct.unpack_from('<16s16sQQIIIII', buf, sec_off)
        s_seg = seg_raw.split(b'\x00', 1)[0].decode('ascii', errors='replace')
        if s_seg == '__TEXT' and (flags & MACHO_EXEC_SECTION_FLAGS) != 0 and size > 0:
          exec_sections[sect_index] = (addr, addr + size)
        sec_off += 80
    elif cmd == LC_SYMTAB and cmd_off + 24 <= cmd_end:
      symoff, nsyms, stroff, strsize = struct.unpack_from('<IIII', buf, cmd_off + 8)
      symtab_cmd = (symoff, nsyms, stroff, strsize)
    cmd_off += cmdsize

  if symtab_cmd is None:
    raise ValueError('Mach-O is missing LC_SYMTAB')
  symoff, nsyms, stroff, strsize = symtab_cmd
  strtab = buf[stroff:stroff + strsize]

  by_section: dict[int, list[tuple[int, str]]] = {}
  nlist_struct = struct.Struct('<IBBHQ')
  for i in range(nsyms):
    off = symoff + i * nlist_struct.size
    if off + nlist_struct.size > len(buf):
      break
    n_strx, n_type, n_sect, _, n_value = nlist_struct.unpack_from(buf, off)
    if (n_type & N_STAB) != 0:
      continue
    if (n_type & N_TYPE) != N_SECT:
      continue
    sec_bounds = exec_sections.get(n_sect)
    if sec_bounds is None:
      continue
    sec_start, sec_end = sec_bounds
    if n_value < sec_start or n_value >= sec_end:
      continue
    name = _read_cstr(strtab, n_strx)
    if not name or MACHO_TEMP_LABEL_RE.match(name):
      continue
    by_section.setdefault(n_sect, []).append((n_value, name))

  ranges: list[tuple[int, int, str]] = []
  for n_sect, syms in by_section.items():
    _, sec_end = exec_sections[n_sect]
    syms.sort(key=lambda item: (item[0], len(item[1])))
    # Deduplicate symbols sharing the same address before computing sizes.
    unique_syms: list[tuple[int, str]] = []
    for addr, name in syms:
      if unique_syms and unique_syms[-1][0] == addr:
        continue
      unique_syms.append((addr, name))
    for idx, (addr, name) in enumerate(unique_syms):
      next_addr = unique_syms[idx + 1][0] if idx + 1 < len(unique_syms) else sec_end
      size = next_addr - addr
      rel_start = addr - text_vmaddr
      if size <= 0 or rel_start < 0 or rel_start > MAX_UINT32 or size > MAX_UINT32:
        continue
      ranges.append((rel_start, size, name))

  return ranges


def _merge_fallback_ranges(
    primary: list[tuple[int, int, str]],
    fallback: list[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
  """Keep all primary ranges and add non-overlapping fallback ranges."""
  if not primary:
    return fallback
  if not fallback:
    return primary

  sorted_primary = sorted(primary, key=lambda r: (r[0], -r[1]))
  # Deduplicate identical starts in primary and clamp overlaps.
  clean_primary: list[tuple[int, int, str]] = []
  for start, size, name in sorted_primary:
    if size <= 0 or not name:
      continue
    if clean_primary and clean_primary[-1][0] == start:
      continue
    clean_primary.append((start, size, name))

  merged = list(clean_primary)
  sorted_fallback = sorted(fallback, key=lambda r: (r[0], -r[1]))
  p_idx = 0
  max_p_end = 0
  for start, size, name in sorted_fallback:
    if size <= 0 or not name:
      continue
    while p_idx < len(clean_primary) and clean_primary[p_idx][0] <= start:
      max_p_end = max(max_p_end, clean_primary[p_idx][0] + clean_primary[p_idx][1])
      p_idx += 1
    if start < max_p_end:
      continue
    end = start + size
    if p_idx < len(clean_primary):
      end = min(end, clean_primary[p_idx][0])
    if end > start:
      merged.append((start, end - start, name))
  return merged


def _demangle_msvc_names(names: list[str]) -> list[str]:
  """Demangle MSVC decorated names (`?...`) via Windows dbghelp.dll when available."""
  if sys.platform != 'win32':
    return names
  try:
    import ctypes

    dbghelp = ctypes.windll.dbghelp
    undecorate = dbghelp.UnDecorateSymbolName
    undecorate.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32]
    undecorate.restype = ctypes.c_uint32
    # UNDNAME_NO_MS_KEYWORDS | UNDNAME_NO_FUNCTION_RETURNS | UNDNAME_NO_ACCESS_SPECIFIERS | UNDNAME_NO_THROW_SIGNATURES
    flags = 0x0002 | 0x0004 | 0x0080 | 0x0100
    buf = ctypes.create_string_buffer(2048)
  except Exception:  # noqa: BLE001
    return names

  out: list[str] = []
  for name in names:
    if name.startswith('?'):
      try:
        n = undecorate(name.encode('utf-8', errors='replace'), buf, len(buf), flags)
        if n > 0:
          decoded = buf.value.decode('utf-8', errors='replace').strip()
          if decoded:
            out.append(decoded)
            continue
      except Exception:  # noqa: BLE001
        pass
    out.append(name)
  return out


def _read_cstr_bounded(buf: bytes | memoryview, offset: int, limit: int) -> str:
  if offset < 0 or offset >= limit:
    return ''
  chunk = bytes(buf[offset:limit])
  end = chunk.find(b'\x00')
  if end >= 0:
    chunk = chunk[:end]
  return chunk.decode('utf-8', errors='replace')


def _extract_pdb_ranges(data: bytes) -> list[tuple[int, int, str]]:
  """Parse a Microsoft PDB 7.00 (MSF) file and return `(rva, size, name)` ranges."""
  if len(data) < 56 or data[:32] != PDB_MAGIC:
    raise ValueError('Not a Microsoft PDB 7.00 (MSF) file')

  block_size, _, num_blocks, num_dir_bytes, _, block_map_addr = struct.unpack_from(
      '<IIIIII', data, 32
  )
  if block_size not in (512, 1024, 2048, 4096, 8192, 16384, 32768):
    raise ValueError(f'Unsupported PDB block size: {block_size}')
  if num_dir_bytes == 0:
    raise ValueError('Empty PDB stream directory')

  def read_blocks(block_indices: list[int], total_size: int) -> bytes:
    if total_size <= 0:
      return b''
    out = bytearray()
    remaining = total_size
    for blk in block_indices:
      if remaining <= 0:
        break
      off = blk * block_size
      if off < 0 or off >= len(data):
        raise ValueError(f'PDB block index out of range: {blk} (num_blocks={num_blocks})')
      take = min(block_size, remaining, len(data) - off)
      out.extend(data[off:off + take])
      remaining -= take
    return bytes(out)

  num_dir_blocks = (num_dir_bytes + block_size - 1) // block_size
  dir_map_off = block_map_addr * block_size
  if dir_map_off + num_dir_blocks * 4 > len(data):
    raise ValueError('PDB directory block map out of bounds')
  dir_block_indices = list(struct.unpack_from(f'<{num_dir_blocks}I', data, dir_map_off))
  dir_bytes = read_blocks(dir_block_indices, num_dir_bytes)

  if len(dir_bytes) < 4:
    raise ValueError('Truncated PDB stream directory')
  num_streams, = struct.unpack_from('<I', dir_bytes, 0)
  sizes_end = 4 + num_streams * 4
  if sizes_end > len(dir_bytes):
    raise ValueError('Truncated PDB stream sizes table')
  stream_sizes = list(struct.unpack_from(f'<{num_streams}I', dir_bytes, 4))

  stream_blocks: list[list[int]] = []
  pos = sizes_end
  for sz in stream_sizes:
    if sz == 0xFFFFFFFF or sz == 0:
      stream_blocks.append([])
      continue
    n_blk = (sz + block_size - 1) // block_size
    if pos + n_blk * 4 > len(dir_bytes):
      raise ValueError('Truncated PDB stream block list')
    stream_blocks.append(list(struct.unpack_from(f'<{n_blk}I', dir_bytes, pos)))
    pos += n_blk * 4

  def read_stream(stream_idx: int) -> bytes:
    if stream_idx < 0 or stream_idx >= num_streams:
      return b''
    sz = stream_sizes[stream_idx]
    if sz == 0xFFFFFFFF or sz == 0:
      return b''
    return read_blocks(stream_blocks[stream_idx], sz)

  # Stream 3 is the DBI (Debug Info) stream.
  dbi = read_stream(3)
  if len(dbi) < 64:
    raise ValueError('PDB DBI stream (stream 3) is missing or truncated')

  sym_record_stream, = struct.unpack_from('<H', dbi, 20)
  (
      mod_info_size,
      sec_contrib_size,
      sec_map_size,
      src_info_size,
      type_server_size,
      _mfc_type_idx,
      opt_dbg_hdr_size,
      ec_substream_size,
  ) = struct.unpack_from('<iiiiiIii', dbi, 24)

  mod_info_off = 64
  mod_info_end = mod_info_off + max(0, mod_info_size)
  opt_dbg_off = (
      mod_info_end
      + max(0, sec_contrib_size)
      + max(0, sec_map_size)
      + max(0, src_info_size)
      + max(0, type_server_size)
      + max(0, ec_substream_size)
  )
  opt_dbg_end = min(len(dbi), opt_dbg_off + max(0, opt_dbg_hdr_size))

  # Parse Optional Debug Header to find the PE section header stream (index 5, fallback 10).
  sec_hdr_stream_idx = 0xFFFF
  if opt_dbg_off + 12 <= opt_dbg_end:
    opt_indices = struct.unpack_from(
        f'<{(opt_dbg_end - opt_dbg_off) // 2}H', dbi, opt_dbg_off
    )
    if len(opt_indices) > 5 and opt_indices[5] != 0xFFFF:
      sec_hdr_stream_idx = opt_indices[5]
    elif len(opt_indices) > 10 and opt_indices[10] != 0xFFFF:
      sec_hdr_stream_idx = opt_indices[10]

  if sec_hdr_stream_idx == 0xFFFF:
    raise ValueError('PDB DBI stream has no PE section header stream')

  sec_stream = read_stream(sec_hdr_stream_idx)
  # 1-based PE section index -> (virtual_address, span, is_executable)
  exec_sections: dict[int, tuple[int, int]] = {}
  for idx in range(len(sec_stream) // 40):
    off = idx * 40
    virt_size, virt_addr, raw_size = struct.unpack_from('<III', sec_stream, off + 8)
    chars, = struct.unpack_from('<I', sec_stream, off + 36)
    span = max(virt_size, raw_size)
    if (chars & PE_SCN_MEM_EXECUTE) != 0 and span > 0:
      exec_sections[idx + 1] = (virt_addr, virt_addr + span)

  if not exec_sections:
    raise ValueError('PDB PE section headers contain no executable sections')

  # 1. Extract primary function ranges (`S_*PROC32`) from every module symbol stream.
  proc_ranges: list[tuple[int, int, str]] = []
  mpos = mod_info_off
  while mpos + 64 <= min(mod_info_end, len(dbi)):
    mod_sym_stream, sym_byte_size = struct.unpack_from('<HI', dbi, mpos + 34)
    # Skip ModuleName\0 and ObjFileName\0, then align to 4 bytes.
    str_pos = mpos + 64
    nul1 = dbi.find(b'\x00', str_pos, mod_info_end)
    if nul1 < 0:
      break
    nul2 = dbi.find(b'\x00', nul1 + 1, mod_info_end)
    if nul2 < 0:
      break
    mpos = (nul2 + 1 + 3) & ~3

    if mod_sym_stream == 0xFFFF or sym_byte_size <= 4:
      continue
    mod_syms = read_stream(mod_sym_stream)
    sym_limit = min(len(mod_syms), sym_byte_size)
    if sym_limit <= 4:
      continue
    spos = 4  # Skip 4-byte CodeView signature (CV_SIGNATURE_C13 = 4).
    while spos + 4 <= sym_limit:
      rec_len, rec_kind = struct.unpack_from('<HH', mod_syms, spos)
      if rec_len < 2:
        break
      next_spos = spos + 2 + rec_len
      if next_spos > sym_limit:
        break
      if rec_kind in CV_PROC32_KINDS and rec_len >= 38:
        payload = spos + 4
        code_size, = struct.unpack_from('<I', mod_syms, payload + 12)
        code_offset, segment = struct.unpack_from('<IH', mod_syms, payload + 28)
        bounds = exec_sections.get(segment)
        if bounds is not None and code_size > 0:
          sec_rva, sec_end = bounds
          rva = sec_rva + code_offset
          if sec_rva <= rva < sec_end and rva <= MAX_UINT32 and code_size <= MAX_UINT32:
            name = _read_cstr_bounded(mod_syms, payload + 35, next_spos)
            if name:
              proc_ranges.append((rva, code_size, name))
      spos = next_spos

  # 2. Extract public symbols (`S_PUB32`) from SymRecordStream to cover Rust/ASM/export thunks.
  pub_by_section: dict[int, list[tuple[int, str]]] = {}
  if sym_record_stream != 0xFFFF:
    sym_stream = read_stream(sym_record_stream)
    spos = 0
    sym_limit = len(sym_stream)
    while spos + 4 <= sym_limit:
      rec_len, rec_kind = struct.unpack_from('<HH', sym_stream, spos)
      if rec_len < 2:
        break
      next_spos = spos + 2 + rec_len
      if next_spos > sym_limit:
        break
      if rec_kind == CV_S_PUB32 and rec_len >= 13:
        payload = spos + 4
        _flags, offset, segment = struct.unpack_from('<IIH', sym_stream, payload)
        bounds = exec_sections.get(segment)
        if bounds is not None:
          sec_rva, sec_end = bounds
          rva = sec_rva + offset
          if sec_rva <= rva < sec_end and rva <= MAX_UINT32:
            name = _read_cstr_bounded(sym_stream, payload + 10, next_spos)
            if name and not name.startswith('??_C@') and not name.startswith('__imp_'):
              pub_by_section.setdefault(segment, []).append((rva, name))
      spos = next_spos

  pub_ranges: list[tuple[int, int, str]] = []
  for segment, syms in pub_by_section.items():
    _, sec_end = exec_sections[segment]
    syms.sort(key=lambda item: (item[0], len(item[1])))
    unique_syms: list[tuple[int, str]] = []
    for rva, name in syms:
      if unique_syms and unique_syms[-1][0] == rva:
        continue
      unique_syms.append((rva, name))
    for idx, (rva, name) in enumerate(unique_syms):
      next_rva = unique_syms[idx + 1][0] if idx + 1 < len(unique_syms) else sec_end
      size = next_rva - rva
      if 0 < size <= MAX_UINT32:
        pub_ranges.append((rva, size, name))

  return _merge_fallback_ranges(proc_ranges, pub_ranges)


def _find_cxxfilt() -> str | None:
  for candidate in ('llvm-cxxfilt', 'c++filt'):
    found = shutil.which(candidate)
    if found:
      return found
  return None


def _demangle_names(names: list[str], is_macho: bool) -> list[str]:
  tool = _find_cxxfilt()
  if not tool:
    return names

  indices: list[int] = []
  to_demangle: list[str] = []
  for idx, raw in enumerate(names):
    # Strip Mach-O single leading underscore for C++/Rust mangled symbols so
    # both GNU c++filt and llvm-cxxfilt consistently demangle them.
    s = raw[1:] if is_macho and raw.startswith('__Z') else raw
    if s.startswith('_Z') or s.startswith('_R'):
      indices.append(idx)
      to_demangle.append(s)

  if not to_demangle:
    return names

  try:
    res = subprocess.run(
        [tool, '--no-strip-underscore'] if 'llvm-cxxfilt' in Path(tool).name else [tool, '-n'],
        input='\n'.join(to_demangle) + '\n',
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if res.returncode != 0:
      # Fallback without flags (older BSD/GNU c++filt variants).
      res = subprocess.run(
          [tool],
          input='\n'.join(to_demangle) + '\n',
          capture_output=True,
          text=True,
          check=False,
          timeout=60,
      )
    if res.returncode == 0:
      out_lines = res.stdout.splitlines()
      if len(out_lines) == len(to_demangle):
        result = list(names)
        for idx, demangled in zip(indices, out_lines):
          if demangled:
            result[idx] = demangled
        return result
  except Exception:  # noqa: BLE001
    pass

  return names


def _clean_macho_c_prefix(name: str, is_macho: bool) -> str:
  # Strip single leading underscore on plain C symbols on Darwin (e.g. `_shorebird_report_crash`)
  # while leaving Objective-C selectors (`-[...]`, `+[...]`) untouched.
  if is_macho and name.startswith('_') and not name.startswith('__Z') and not name.startswith('__R'):
    return name[1:]
  return name


def encode_sbsy_v1(image_name: str, ranges: list[tuple[int, int, str]]) -> bytes:
  """Encode sorted, non-overlapping (start, size, name) ranges into SBSY v1."""
  # Sort by start ascending, preferring larger size on identical start, and deduplicate starts.
  sorted_raw = sorted(ranges, key=lambda r: (r[0], -r[1], r[2]))
  deduped: list[tuple[int, int, str]] = []
  for start, size, name in sorted_raw:
    if size <= 0 or start < 0 or start > MAX_UINT32 or size > MAX_UINT32 or not name:
      continue
    if deduped and deduped[-1][0] == start:
      continue
    deduped.append((start, size, name))

  str_buf = bytearray()
  str_offsets: dict[str, int] = {}

  def intern(s: str) -> int:
    existing = str_offsets.get(s)
    if existing is not None:
      return existing
    off = len(str_buf)
    str_buf.extend(s.encode('utf-8'))
    str_buf.append(0)
    str_offsets[s] = off
    return off

  img_name_off = intern(image_name)
  rows: list[tuple[int, int, int, int]] = []
  for start, size, name in deduped:
    name_off = intern(name)
    if name_off > MAX_UINT32:
      continue
    rows.append((0, start, size, name_off))

  out = bytearray(SBSY_HEADER_SIZE + 4 + len(rows) * SBSY_RANGE_SIZE + len(str_buf))
  struct.pack_into(
      '<4sHHHHII',
      out,
      0,
      SBSY_MAGIC,
      SBSY_VERSION,
      0,  # flags
      1,  # image_count
      0,  # reserved
      len(rows),
      len(str_buf),
  )
  struct.pack_into('<I', out, SBSY_HEADER_SIZE, img_name_off)
  pos = SBSY_HEADER_SIZE + 4
  for img_idx, start, size, name_off in rows:
    struct.pack_into('<HHIII', out, pos, img_idx, 0, start, size, name_off)
    pos += SBSY_RANGE_SIZE
  out[pos:pos + len(str_buf)] = str_buf
  return bytes(out)


def verify_sbsy_gz(
    gz_path: Path,
    *,
    expected_image: str = 'engine',
    min_symbols: int = 500,
    require_substrings: list[str] | None = None,
) -> tuple[int, list[str]]:
  """Strictly parse and self-check an SBSY v1 .sbsy.gz file."""
  raw = gzip.decompress(gz_path.read_bytes())
  if len(raw) < SBSY_HEADER_SIZE:
    raise ValueError(f'SBSY payload too short: {len(raw)} bytes')

  magic, version, flags, image_count, reserved, range_count, str_len = struct.unpack_from(
      '<4sHHHHII', raw, 0
  )
  if magic != SBSY_MAGIC:
    raise ValueError(f'Invalid SBSY magic: {magic!r}')
  if version != SBSY_VERSION:
    raise ValueError(f'Invalid SBSY version: {version}')
  if flags != 0 or reserved != 0:
    raise ValueError(f'Non-zero SBSY flags/reserved: flags={flags} reserved={reserved}')
  if image_count < 1:
    raise ValueError('SBSY image_count must be >= 1')

  expected_len = SBSY_HEADER_SIZE + image_count * 4 + range_count * SBSY_RANGE_SIZE + str_len
  if len(raw) != expected_len:
    raise ValueError(f'SBSY length mismatch: got {len(raw)}, expected {expected_len}')

  str_base = SBSY_HEADER_SIZE + image_count * 4 + range_count * SBSY_RANGE_SIZE
  str_table = raw[str_base:]

  images: list[str] = []
  for i in range(image_count):
    off, = struct.unpack_from('<I', raw, SBSY_HEADER_SIZE + i * 4)
    if off >= str_len:
      raise ValueError(f'Image name offset out of range: {off}')
    images.append(_read_cstr(str_table, off))

  if expected_image not in images:
    raise ValueError(f'Expected image {expected_image!r} not in {images!r}')
  target_img_idx = images.index(expected_image)

  starts: list[int] = []
  sizes: list[int] = []
  names: list[str] = []
  prev_start = -1
  pos = SBSY_HEADER_SIZE + image_count * 4
  for _ in range(range_count):
    img_idx, row_res, start, size, name_off = struct.unpack_from('<HHIII', raw, pos)
    pos += SBSY_RANGE_SIZE
    if row_res != 0:
      raise ValueError(f'Non-zero row reserved field: {row_res}')
    if img_idx >= image_count:
      raise ValueError(f'Row image_index out of range: {img_idx}')
    if size == 0:
      raise ValueError(f'Zero-sized range at start=0x{start:x}')
    if name_off >= str_len:
      raise ValueError(f'Name offset out of range: {name_off}')
    if img_idx == target_img_idx:
      if start <= prev_start:
        raise ValueError(f'Ranges not strictly increasing: 0x{prev_start:x} >= 0x{start:x}')
      prev_start = start
      starts.append(start)
      sizes.append(size)
      names.append(_read_cstr(str_table, name_off))

  if len(starts) < min_symbols:
    raise ValueError(f'Too few engine symbols: {len(starts)} < {min_symbols}')

  def lookup(pc_offset: int) -> str | None:
    idx = bisect.bisect_right(starts, pc_offset) - 1
    if idx >= 0 and pc_offset < starts[idx] + sizes[idx]:
      return names[idx]
    return None

  # Verify binary-search hit on sampled symbols (first, middle, last, and required symbols).
  sample_indices = sorted({0, len(starts) // 3, len(starts) // 2, (2 * len(starts)) // 3, len(starts) - 1})
  sampled_hits: list[str] = []
  for idx in sample_indices:
    probe = starts[idx] + sizes[idx] // 2
    hit = lookup(probe)
    if hit != names[idx]:
      raise ValueError(f'Binary search mismatch at 0x{probe:x}: got {hit!r}, want {names[idx]!r}')
    sampled_hits.append(f'{names[idx]}@0x{starts[idx]:x}+0x{sizes[idx]:x}')

  for needle in require_substrings or []:
    matched_idx = next((i for i, n in enumerate(names) if needle in n), None)
    if matched_idx is None:
      raise ValueError(f'Required engine symbol substring {needle!r} not found in {len(names)} symbols')
    probe = starts[matched_idx] + sizes[matched_idx] // 2
    hit = lookup(probe)
    if hit != names[matched_idx]:
      raise ValueError(f'Lookup mismatch for required symbol {needle!r}: got {hit!r}')
    sampled_hits.append(f'[req:{needle}] {names[matched_idx]}@0x{starts[matched_idx]:x}')

  return len(starts), sampled_hits


def main() -> int:
  parser = argparse.ArgumentParser(
      description='Extract SBSY v1 engine symbol index (.sbsy.gz) from an unstripped engine binary.'
  )
  parser.add_argument(
      '--input',
      action='append',
      required=True,
      help='Path to unstripped engine binary/dSYM (may be passed multiple times; first existing file is used).',
  )
  parser.add_argument('--output', type=Path, required=True, help='Output .sbsy.gz file path.')
  parser.add_argument('--arch', default=None, help='Mach-O slice arch for universal binaries (arm64|x86_64).')
  parser.add_argument('--image', default='engine', help='SBSY image name (default: engine).')
  parser.add_argument('--min-symbols', type=int, default=500, help='Minimum symbol count for self-check.')
  parser.add_argument(
      '--require-symbol',
      action='append',
      default=[],
      help='Substring that must match at least one extracted symbol during self-check (repeatable).',
  )
  parser.add_argument('--no-demangle', action='store_true', help='Skip C++/Rust symbol demangling.')
  args = parser.parse_args()

  src_path: Path | None = None
  for candidate in args.input:
    p = Path(candidate)
    if p.is_file():
      src_path = p
      break
  if src_path is None:
    print(f'[extract_engine_sbsy] No existing input file found among: {args.input}', file=sys.stderr)
    return 1

  data = src_path.read_bytes()
  is_macho = False
  is_pdb = False
  if data[:4] == ELF_MAGIC:
    raw_ranges = _extract_elf_ranges(data)
  elif data[:32] == PDB_MAGIC:
    is_pdb = True
    raw_ranges = _extract_pdb_ranges(data)
  else:
    is_macho = True
    raw_ranges = _extract_macho_ranges(data, args.arch)

  if not raw_ranges:
    print(f'[extract_engine_sbsy] Extracted 0 function ranges from {src_path}', file=sys.stderr)
    return 1

  if not args.no_demangle:
    if is_pdb:
      demangled = _demangle_msvc_names([r[2] for r in raw_ranges])
      demangled = _demangle_names(demangled, is_macho=False)
    else:
      demangled = _demangle_names([r[2] for r in raw_ranges], is_macho=is_macho)
    ranges = [
        (start, size, _clean_macho_c_prefix(name, is_macho))
        for (start, size, _), name in zip(raw_ranges, demangled)
    ]
  else:
    ranges = [
        (start, size, _clean_macho_c_prefix(name, is_macho))
        for start, size, name in raw_ranges
    ]

  sbsy_bytes = encode_sbsy_v1(args.image, ranges)
  args.output.parent.mkdir(parents=True, exist_ok=True)
  with args.output.open('wb') as f:
    with gzip.GzipFile(filename='', mode='wb', fileobj=f, mtime=0, compresslevel=6) as gz:
      gz.write(sbsy_bytes)

  count, samples = verify_sbsy_gz(
      args.output,
      expected_image=args.image,
      min_symbols=args.min_symbols,
      require_substrings=args.require_symbol,
  )
  raw_mib = len(sbsy_bytes) / (1024 * 1024)
  gz_mib = args.output.stat().st_size / (1024 * 1024)
  print(
      f'[extract_engine_sbsy] OK: {src_path} -> {args.output} '
      f'({count} symbols, {raw_mib:.2f} MiB raw / {gz_mib:.2f} MiB gz)'
  )
  for s in samples:
    print(f'  sample: {s}')
  return 0


if __name__ == '__main__':
  sys.exit(main())
