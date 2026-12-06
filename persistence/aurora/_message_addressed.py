"""Public physical addressed-message operations; legacy unsupported remains explicit."""
from ._base import Context, refuse
from .coordination_cp.transcript_addressed import edit, resolve


class AuroraAddressedMessages:
    _ctx: Context

    def ensure_display_index(self,session_id):
        if self._ctx.coordination_owner is None:refuse('messages.ensure_display_index')
        from .coordination_cp.transcript_detached import ensure_display
        return ensure_display(self._ctx,session_id)

    def _physical_addressed(self,verb,session_id,**values):
        if self._ctx.coordination_owner is None:
            name={'content':'set_user_message_content','deactivate':'deactivate_message',
                  'deactivate_kind':'deactivate_messages_by_display_kind',
                  'kind':'set_latest_matching_message_display_kind','latest_api':'set_latest_user_api_content',
                  'api':'set_message_api_content'}[verb]
            refuse(f'messages.{name}')
        return edit(self._ctx,session_id,verb,**values)

    def set_user_message_content(self,session_id,message_id,content,display_metadata=None):
        return self._physical_addressed('content',session_id,rid=message_id,content=content,metadata=display_metadata)

    def deactivate_message(self,session_id,message_id):
        return self._physical_addressed('deactivate',session_id,rid=message_id)

    def deactivate_messages_by_display_kind(self,session_id,display_kind):
        return self._physical_addressed('deactivate_kind',session_id,kind=display_kind)

    def set_latest_matching_message_display_kind(self,session_id,*,role,content,display_kind,display_metadata=None):
        return self._physical_addressed('kind',session_id,role=role,content=content,kind=display_kind,metadata=display_metadata)

    def set_latest_user_api_content(self,session_id,content,api_content):
        return self._physical_addressed('latest_api',session_id,content=content,api=api_content)

    def set_message_api_content(self,session_id,message_id,content,api_content):
        return self._physical_addressed('api',session_id,rid=message_id,content=content,api=api_content)

    def resolve_active_row_id(self,session_id,message_id):
        if self._ctx.coordination_owner is None:refuse('messages.resolve_active_row_id')
        return resolve(self._ctx,session_id,message_id)
