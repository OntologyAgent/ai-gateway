"""最小纯 Python Parquet 写入器（V1.1 阶段 4 导出用）。

只支持导出所需的扁平、非空列（string / int64 / bool），PLAIN 编码、UNCOMPRESSED、单个行组。
不引入 pyarrow 等重依赖；文件格式遵循 Apache Parquet 规范，可被标准读取器打开。
"""

from __future__ import annotations

import struct
from typing import Any, Iterable

# Parquet Type 枚举
TYPE_BOOLEAN = 0
TYPE_INT64 = 2
TYPE_BYTE_ARRAY = 6

# Encoding / CompressionCodec / PageType / Repetition
ENC_PLAIN = 0
ENC_RLE = 3
CODEC_UNCOMPRESSED = 0
PAGE_DATA = 0
REPETITION_REQUIRED = 0

# Thrift compact protocol 类型
CT_STOP = 0
CT_TRUE = 1
CT_FALSE = 2
CT_BYTE = 3
CT_I16 = 4
CT_I32 = 5
CT_I64 = 6
CT_BINARY = 8
CT_LIST = 9
CT_STRUCT = 12


def _varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("varint 不能为负")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _zigzag(value: int) -> int:
    return (value << 1) if value >= 0 else ((-value << 1) - 1)


def _field(delta: int, ctype: int) -> bytes:
    if 1 <= delta <= 15:
        return bytes([(delta << 4) | ctype])
    return bytes([ctype]) + _varint(_zigzag(delta))


def _i32(value: int) -> bytes:
    return _varint(_zigzag(int(value)))


def _i64(value: int) -> bytes:
    return _varint(_zigzag(int(value)))


def _binary(value: str | bytes) -> bytes:
    data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return _varint(len(data)) + data


class _Struct:
    """按字段号升序写 Thrift compact struct 字段。"""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.last_id = 0

    def _header(self, field_id: int, ctype: int) -> None:
        if field_id <= self.last_id:
            raise ValueError("字段号必须升序")
        self.buf.extend(_field(field_id - self.last_id, ctype))
        self.last_id = field_id

    def i32(self, field_id: int, value: int) -> "_Struct":
        self._header(field_id, CT_I32)
        self.buf.extend(_i32(value))
        return self

    def i64(self, field_id: int, value: int) -> "_Struct":
        self._header(field_id, CT_I64)
        self.buf.extend(_i64(value))
        return self

    def binary(self, field_id: int, value: str | bytes) -> "_Struct":
        self._header(field_id, CT_BINARY)
        self.buf.extend(_binary(value))
        return self

    def struct(self, field_id: int, nested: "_Struct") -> "_Struct":
        self._header(field_id, CT_STRUCT)
        self.buf.extend(nested.finish())
        return self

    def list_header(self, field_id: int, elem_type: int, size: int) -> None:
        self._header(field_id, CT_LIST)
        if size < 15:
            self.buf.append((size << 4) | elem_type)
        else:
            self.buf.append(0xF0 | elem_type)
            self.buf.extend(_varint(size))

    def list_i32(self, field_id: int, values: Iterable[int]) -> "_Struct":
        items = list(values)
        self.list_header(field_id, CT_I32, len(items))
        for value in items:
            self.buf.extend(_i32(value))
        return self

    def list_binary(self, field_id: int, values: Iterable[str | bytes]) -> "_Struct":
        items = list(values)
        self.list_header(field_id, CT_BINARY, len(items))
        for value in items:
            self.buf.extend(_binary(value))
        return self

    def list_struct(self, field_id: int, items: Iterable["_Struct"]) -> "_Struct":
        values = list(items)
        self.list_header(field_id, CT_STRUCT, len(values))
        for item in values:
            self.buf.extend(item.finish())
        return self

    def finish(self) -> bytes:
        return bytes(self.buf) + bytes([CT_STOP])


def _type_code(kind: str) -> int:
    if kind == "string":
        return TYPE_BYTE_ARRAY
    if kind == "int64":
        return TYPE_INT64
    if kind == "bool":
        return TYPE_BOOLEAN
    raise ValueError("不支持的 Parquet 列类型：" + kind)


def _plain_values(kind: str, values: list[Any]) -> bytes:
    if kind == "string":
        out = bytearray()
        for value in values:
            if value is None:
                data = b""
            elif isinstance(value, bytes):
                data = value
            else:
                data = str(value).encode("utf-8")
            out.extend(struct.pack("<I", len(data)))
            out.extend(data)
        return bytes(out)
    if kind == "int64":
        out = bytearray()
        for value in values:
            try:
                number = 0 if value is None else int(value)
            except (TypeError, ValueError):
                number = 0
            out.extend(struct.pack("<q", number))
        return bytes(out)
    if kind == "bool":
        out = bytearray()
        current = 0
        bit = 0
        for value in values:
            if value:
                current |= 1 << bit
            bit += 1
            if bit == 8:
                out.append(current)
                current = 0
                bit = 0
        if bit:
            out.append(current)
        return bytes(out)
    raise ValueError("不支持的 Parquet 列类型：" + kind)


def _schema_element(name: str, kind: str | None = None, num_children: int | None = None) -> _Struct:
    item = _Struct()
    if kind is not None:
        item.i32(1, _type_code(kind))
    if kind is not None:
        item.i32(3, REPETITION_REQUIRED)
    item.binary(4, name)
    if kind == "string":
        item.i32(6, 0)  # ConvertedType.UTF8
    if num_children is not None:
        item.i32(5, num_children)
    return item


def _data_page_header(num_values: int) -> _Struct:
    inner = _Struct()
    inner.i32(1, num_values)
    inner.i32(2, ENC_PLAIN)
    inner.i32(3, ENC_RLE)
    inner.i32(4, ENC_RLE)
    header = _Struct()
    header.i32(1, PAGE_DATA)
    return header, inner


def write_parquet(columns: list[tuple[str, str, list[Any]]]) -> bytes:
    """按 [(列名, 类型, 值列表)] 生成 Parquet 文件字节；所有列必须等长且非空。"""
    if not columns:
        raise ValueError("至少需要一列")
    row_count = len(columns[0][2])
    for name, _kind, values in columns:
        if len(values) != row_count:
            raise ValueError("列长度不一致：" + name)
    out = bytearray(b"PAR1")
    chunks: list[tuple[int, int, int, str, str]] = []
    for name, kind, values in columns:
        values_list = list(values)
        num_values = len(values_list)
        page_data = _plain_values(kind, values_list)
        header_obj, page_inner = _data_page_header(num_values)
        header_obj.i32(2, len(page_data))
        header_obj.i32(3, len(page_data))
        header_obj.struct(5, page_inner)
        page_header = header_obj.finish()
        data_offset = len(out)
        out.extend(page_header)
        out.extend(page_data)
        total_size = len(page_header) + len(page_data)
        chunks.append((data_offset, total_size, num_values, name, kind))

    schema_items: list[_Struct] = [_schema_element("schema", None, len(columns))]
    for name, kind, _values in columns:
        schema_items.append(_schema_element(name, kind))

    column_chunks: list[_Struct] = []
    for data_offset, total_size, num_values, name, kind in chunks:
        meta = _Struct()
        meta.i32(1, _type_code(kind))
        meta.list_i32(2, [ENC_PLAIN])
        meta.list_binary(3, [name])
        meta.i32(4, CODEC_UNCOMPRESSED)
        meta.i64(5, num_values)
        meta.i64(6, total_size)
        meta.i64(7, total_size)
        meta.i64(9, data_offset)
        chunk = _Struct()
        chunk.i64(2, data_offset)
        chunk.struct(3, meta)
        column_chunks.append(chunk)

    row_group = _Struct()
    row_group.list_struct(1, column_chunks)
    row_group.i64(2, sum(item[1] for item in chunks))
    row_group.i64(3, row_count)

    footer = _Struct()
    footer.i32(1, 1)
    footer.list_struct(2, schema_items)
    footer.i64(3, row_count)
    footer.list_struct(4, [row_group])
    footer.binary(6, "aigateway-admin")
    footer_bytes = footer.finish()
    out.extend(footer_bytes)
    out.extend(struct.pack("<I", len(footer_bytes)))
    out.extend(b"PAR1")
    return bytes(out)
