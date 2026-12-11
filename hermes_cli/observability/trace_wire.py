"""Minimal OTLP protobuf encoder for our closed span schema, no SDK globals.

Field numbers follow opentelemetry.proto trace/v1/trace.proto and common/v1.
Unknown application attributes cannot enter this encoder. Wire compatibility
is additionally exercised against the real local VictoriaTraces collector.
"""
import struct


def varint(value):
    value = int(value)
    output = bytearray()
    while value > 127:
        output.append((value & 127) | 128)
        value >>= 7
    output.append(value)
    return bytes(output)


def data(field, value):
    if isinstance(value, str):
        value = value.encode()
    return varint(field << 3 | 2) + varint(len(value)) + value


def number(field, value):
    return varint(field << 3) + varint(value)


def fixed(field, value):
    return varint(field << 3 | 1) + struct.pack('<Q', int(value))


def attribute(key, value):
    return data(1, key) + data(2, value)


def encode(service, spans):
    resource = data(1, attribute('service.name', data(1, service)))
    encoded = []
    for span in spans:
        value = (data(1, bytes.fromhex(span['traceId']))
                 + data(2, bytes.fromhex(span['spanId']))
                 + data(5, span['name']) + number(6, span['kind'])
                 + fixed(7, span['startTimeUnixNano']) + fixed(8, span['endTimeUnixNano'])
                 + data(15, number(3, span['status']['code'])))
        if span.get('parentSpanId'):
            value += data(4, bytes.fromhex(span['parentSpanId']))
        for item in span.get('attributes', []):
            value += data(9, attribute(item['key'], number(3, int(item['value']['intValue']))))
        encoded.append(data(2, value))
    scope_spans = data(1, data(1, 'hermes.http')) + b''.join(encoded)
    return data(1, data(1, resource) + data(2, scope_spans))
