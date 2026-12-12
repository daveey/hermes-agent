"""Typed original-cell wire values for owned CP fixtures."""
import base64


def tagged(value):
    if value is None:
        return ['null', None]
    if type(value) is str:
        return ['text', value]
    if type(value) is int:
        return ['integer', str(value)]
    if type(value) is float:
        return ['real', value.hex()]
    return ['blob', base64.b64encode(value).decode('ascii')]

