"""Unmodified daemon entry; protocol opt-in comes only from fixture config.yaml."""
import runpy

runpy.run_module('gateway.run', run_name='__main__')
