"""SQL-free coordination repositories and side-effect-free snapshot reducers.

Assembly remains in the Aurora backend. The transaction module owns scoped
HTTP/CAS, ownership and lifecycle; repositories implement public domain verbs.
"""
