"""JSON merge patch for fixed metadata edits, preserving JSON1 original tokens.

Only the first duplicate label is updated or removed. Unchanged string/number
spellings and field order survive; no SQL interpreter or database is involved.
"""
from __future__ import annotations

from .json_extract import _Parser
from .json_records import Field, document


def strict_document(raw):
    raw=raw.split('\x00',1)[0]
    parser=_Parser(raw,strict=True)
    parser.value('')
    parser.space()
    if parser.pos!=len(raw):raise ValueError('trailing JSON')
    return document(raw)


def merge(raw, patch):
    try:
        if isinstance(raw,bytes):raw=raw.decode('utf-8')
        _,fields=strict_document(raw) if isinstance(raw,str) else ('{}',[])
    except (ValueError,TypeError):
        fields=[]
    _,patches=document(patch)
    if patches is None:return document(patch)[0]
    fields=[] if fields is None else fields
    # Explicit stack keeps valid depth-1000 retained metadata independent of
    # Python's recursion limit. Only changed object branches are interpreted.
    stack=[(fields,patches,0,None)]
    while stack:
        target,updates,index,parent=stack[-1]
        if index==len(updates):
            result='{'+','.join(f.label+':'+f.value for f in target)+'}'
            stack.pop()
            if parent is None:return result
            parent.value=result
            continue
        update=updates[index]
        stack[-1]=(target,updates,index+1,parent)
        found=next((i for i,f in enumerate(target) if f.key==update.key),None)
        if update.value=='null':
            if found is not None:target.pop(found)
            continue
        if found is None:
            field=Field(update.key,update.label,'{}')
            target.append(field)
        else:field=target[found]
        if update.value.startswith('{'):
            _,children=document(field.value)
            _,child_updates=document(update.value)
            stack.append(([] if children is None else children,child_updates,0,field))
        else:field.value=update.value
    raise AssertionError('unreachable metadata patch')
