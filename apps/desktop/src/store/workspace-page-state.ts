import { atom } from 'nanostores'

/** True while the workspace pane shows a full page (skills/messaging/artifacts/plugin routes) instead of chat. */
export const $workspaceIsPage = atom(false)
