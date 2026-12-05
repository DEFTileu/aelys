import { Check, Folder, Save, SquarePen, Trash2, X } from '../../icons'
import { MarkdownContent } from '../../components/MarkdownContent'
import { RichTextEditor } from '../../components/RichTextEditor'
import { noteWhen, type useNotes } from './useNotes'

export function NotesDetail({ notes }: { notes: ReturnType<typeof useNotes> }) {
  const {
    selected, draft, drafts, projects, projectsAvailable, folders, editing, startEditing,
    finishEditing, backToList, newTag, setNewTag, titleInput, editDraft, compactEditor,
    draftStatus, canWrite, writing, conflictId, saveNote, togglePin, deleteNote,
  } = notes
  if (!selected || !draft) {
    return <section className="nl-card nl-editor"><div className="nl-none"><SquarePen size={32} />Select a note or create a new one</div></section>
  }

  const addTag = () => {
    const name = newTag.trim().replace(/^#/, '').trim()
    if (name && !draft.tags.includes(name)) editDraft({ tags: [...draft.tags, name] })
    setNewTag('')
  }
  const projectName = projects.find(project => project.id === selected.project_id)?.name
  const sourceVersion = new URLSearchParams(window.location.search).get('version')
  const words = draft.body.trim() ? draft.body.trim().split(/\s+/).length : 0

  return <section className="nl-card nl-editor">
    <div className="nl-editor-head">
      <button className="nl-back nl-btn" type="button" onClick={backToList}>← All notes</button>
      <Folder size={16} className="nl-head-folder" />
      {editing ? <>
        <input className="nl-folder-input" value={draft.folder} maxLength={120} list="nl-folder-options" onChange={event => editDraft({ folder: event.target.value })} placeholder="Unfiled" aria-label="Note folder" />
        <datalist id="nl-folder-options">{folders.map(name => <option value={name} key={name} />)}</datalist>
      </> : <span className="nl-folder-name">{selected.folder || 'Unfiled'}</span>}
      <span className="nl-grow" />
      <span className="nl-saved">{drafts[selected.id] ? 'Unsaved changes' : <><Check size={14} />Saved{selected.updated_at ? ` · ${noteWhen(selected.updated_at, '')}` : ''}</>}</span>
      <button className="nl-btn nl-edit-toggle" type="button" onClick={editing ? finishEditing : startEditing}>
        {editing ? 'Close editor' : <><SquarePen size={14} />Edit note</>}
      </button>
      {editing && <>
        <button className="nl-pin" type="button" onClick={() => void togglePin()} disabled={!canWrite || writing} aria-pressed={!!selected.pinned}>{selected.pinned ? 'Unpin' : 'Pin'}</button>
        <button className="nl-delete" type="button" onClick={() => void deleteNote()} disabled={!canWrite || writing} aria-label="Delete note" title="Delete note"><Trash2 size={17} /></button>
      </>}
    </div>
    <div className="nl-editor-body">
      {sourceVersion && Number(sourceVersion) !== selected.version && <p role="status">The AI source refers to version {sourceVersion}. You are reading the current version {selected.version}; the quoted excerpt remains in the chat.</p>}
      {editing ? <>
        <input ref={titleInput} className="nl-title-input" value={draft.title} onChange={event => editDraft({ title: event.target.value })} placeholder="Untitled" aria-label="Note title" />
        <div className="nl-organization">
          <label>Project<select aria-label="Note project" value={(draft.projectId === undefined ? draft.base.project_id : draft.projectId) ?? ''} disabled={!projectsAvailable} onChange={event => editDraft({ projectId: event.target.value || null })}>
            <option value="">No project</option>
            {draft.base.project_id && !projects.some(project => project.id === draft.base.project_id) && <option value={draft.base.project_id}>Current project</option>}
            {projects.map(project => <option value={project.id} key={project.id}>{project.name}</option>)}
          </select></label>
        </div>
        <div className="nl-tag-editor">
          <div className="nl-tags nl-tags--edit">
            {draft.tags.map(name => <button key={name} type="button" onClick={() => editDraft({ tags: draft.tags.filter(value => value !== name) })} aria-label={`Remove tag ${name}`}>#{name}<X size={12} /></button>)}
          </div>
          <div className="nl-tag-add">
            <input value={newTag} maxLength={80} onChange={event => setNewTag(event.target.value)} onKeyDown={event => {
              if (event.key === 'Enter') { event.preventDefault(); addTag() }
            }} placeholder="+ Add tag" aria-label="New tag" />
            <button type="button" className="nl-sr" onClick={addTag}>Add</button>
          </div>
        </div>
        <RichTextEditor value={draft.body} docKey={selected.id} onChange={body => editDraft({ body })} placeholder="Start writing… Type # for a heading, [] for a checklist" minHeight="360px" label="Note body" footer={false} compact={compactEditor} />
      </> : <>
        <h2 className="nl-reading-title">{selected.title || 'Untitled'}</h2>
        {selected.project_id && <div className="nl-organization">Project · {projectName ?? 'Current project'}</div>}
        {!!selected.tags?.length && <div className="nl-note-tags">{selected.tags.map(name => <span key={name}>#{name}</span>)}</div>}
        <MarkdownContent text={selected.markdown_body} />
      </>}
    </div>
    {editing && <>
      <p role="status" className="nl-message">{draftStatus}</p>
      <div className="nl-editor-actions">
        <span>{words} words</span>
        <button className="nl-btn nl-save" type="button" onClick={() => void saveNote()} disabled={!canWrite || writing || conflictId === selected.id}><Save size={14} />Save changes</button>
      </div>
    </>}
  </section>
}
