"""Aurora CLI notification commands; ambient chat fields cannot redirect a SID."""
import json

from gateway.session_context import get_session_env
from hermes_cli.aurora_notifications.client import produce
from hermes_cli.profiles import get_active_profile_name


def command(args, client, as_json):
    current_sid = get_session_env('HERMES_SESSION_ID')
    session_id = getattr(args, 'session_id', None) or current_sid
    if current_sid and session_id != current_sid:
        raise ValueError('notification SID differs from current session')
    for attr, env in (('platform', 'HERMES_SESSION_PLATFORM'),
                      ('chat_id', 'HERMES_SESSION_CHAT_ID'),
                      ('thread_id', 'HERMES_SESSION_THREAD_ID')):
        current = get_session_env(env)
        supplied = getattr(args, attr, None)
        if supplied is not None and current and str(supplied) != str(current):
            raise ValueError('notification target differs from current session')
    profile = get_active_profile_name()
    if getattr(args, 'notifier_profile', None) not in (None, profile):
        raise ValueError('notification profile differs from credential scope')
    action = 'release' if args.kanban_action == 'notify-unsubscribe' else 'subscribe'
    result = produce(client, action=action, session_id=session_id, profile=profile,
                     card_id=args.task_id, kind=getattr(args, 'delivery_mode', None) or 'notify',
                     binding_id=getattr(args, 'binding_id', None))
    if as_json:
        print(json.dumps(result))
    else:
        state = 'Released' if result['binding']['released'] else 'Subscribed'
        print(f"{state} {result['binding']['binding_id']} for {args.task_id}")
    return 0
