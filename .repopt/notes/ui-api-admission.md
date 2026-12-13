# UI API admission responsiveness

Required invariant: HTTP admission filesystem/config/secret reads run off the event loop; profile/secret ContextVar tokens are bound and reset on the request task, not on a worker. asyncio.to_thread copies the incoming app/home context to readers. Keep consent and secondary-profile refusal decisions live per request; do not cache authorization to reduce CPU.

Regression: tests/hermes_cli/test_ui_api_responsiveness.py blocks discovery, consent, secret preparation and secondary routing behind Events while four requests are pending, and requires health to answer before release. test_ui_api_disconnect.py delivers a partial ASGI upload followed by http.disconnect through middleware and requires one upstream attempt, closure and no exception.

Measurement boundary: nonblocking py-spy GIL samples identify synchronous launch_secret_scope/build_profile_secret_scope/load_env_file on the UI main thread. The current live process has substantial background session-panel/ROI computation; a low main-thread sample count does not prove that total process CPU is fixed. Thread-level pidstat, not process-average ps CPU, distinguishes the two.
