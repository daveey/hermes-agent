// Pure path / error helpers for creating and moving sessions into projects.

export const labelKey = (label: string): string => label.trim().toLowerCase()

// projects_db.create_project's refusal when another project already owns the folder.
export const DUPLICATE_FOLDER_RE = /folder already belongs to project '[^']*' \((p_[0-9a-f]+)\)/

/** Default folder for a project created by name alone: `~/code/<slug>`. */
export function newProjectFolder(name: string): string {
  const slug =
    name
      .trim()
      .toLowerCase()
      .replace(/[^\p{L}\p{N}._-]+/gu, '-')
      .replace(/^[-.]+|-+$/g, '') || 'project'

  return `~/code/${slug}`
}
