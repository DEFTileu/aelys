import { DeleteConfirm } from '../../components/DeleteConfirm'
import { useState } from 'react'
import { FileText, Folder, LayoutPanelLeft, Plus, Search, SquarePen } from '../../icons'
import '../desktop/page-tokens.css'
import { NotesDetail } from './NotesDetail'
import { PageSkeleton } from '../../components/PageSkeleton'
import type { ApiStatus } from '../../types'
import '../actual-projects-notes.css'
import '../desktop/notes.css'
import { MobileHeader } from '../../components/MobileHeader'
import { noteWhen, orgColor, snippetOf, useNotes } from './useNotes'

function NotesState({ status, retry }: { status: ApiStatus; retry: () => void }) {
  return <PageSkeleton kind="split" label="notes" phase={status === 'loading' ? 'loading' : 'error'} onRetry={retry} />
}

export function NotesDesktop({ apiStatus }: { apiStatus: ApiStatus }) {
  const state = useNotes(apiStatus)
  const { query, setQuery, folder, setFolder, tag, setTag, compactEditor, mobileEditor, selected, openNote, editing, tags, status, notes, message, writing, conflictId, latestConflict, collection, load, folders, visible, canWrite, showSavedNotice, newNote, reviewLatest, useLatestVersion, deleteTarget, deleteError, setDeleteTarget, confirmDeleteNote } = state
  const [foldersExpanded, setFoldersExpanded] = useState(true)
  const hasNotesView = status === 'ready' || notes.length > 0
  return <div className={`notes-live page${mobileEditor ? ' notes-live--editing' : ''}`} >
    {deleteTarget && <DeleteConfirm kind="note" name={deleteTarget.title || 'Untitled'} busy={writing} error={deleteError} onCancel={() => setDeleteTarget(null)} onConfirm={() => void confirmDeleteNote()} />}
    <MobileHeader sub={mobileEditor ? undefined : `${notes.length} notes`} action={mobileEditor ? undefined : <button type="button" onClick={() => void newNote()}><SquarePen size={16} />New</button>} />
    <div className="nl-toolbar">
      <h1>Notes</h1>
      {hasNotesView && <button className="nl-btn nl-folders-toggle" type="button" aria-expanded={foldersExpanded} aria-controls="notes-folders" onClick={() => setFoldersExpanded(expanded => !expanded)}>
        <LayoutPanelLeft size={16} />{foldersExpanded ? 'Hide folders' : 'Show folders'}
      </button>}
      <button className="nl-btn" type="button" disabled={collection.refreshing} onClick={() => void load()}>Refresh notes</button>
      {(!hasNotesView || !foldersExpanded) && <button className="nl-btn nl-btn--primary" type="button" onClick={() => void newNote()}><Plus size={16} />New note</button>}
    </div>
    {collection.source === 'cached' && <p className="nl-message" role="status">Saved on this device. Connect to verify the latest version.</p>}
    {(message || showSavedNotice) && <p className="nl-message" role="status">{message || 'Changes saved.'}</p>}
    {editing && selected && conflictId === selected.id && <div className="nl-form"><button className="nl-btn" type="button" disabled={!canWrite || writing} onClick={() => void reviewLatest()}>Review latest version</button>{latestConflict?.id === selected.id && <div><p>Server title: {latestConflict.title} (v{latestConflict.version})</p><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{latestConflict.markdown_body}</pre><button className="nl-btn" type="button" onClick={useLatestVersion}>Keep my draft and use this version</button></div>}</div>}
    {!hasNotesView ? <NotesState status={status} retry={() => void load()} /> : <div className={`nl-grid${foldersExpanded ? '' : ' nl-grid--folders-hidden'}`}>
      <section className="nl-card nl-folders" id="notes-folders" hidden={!foldersExpanded}><button className="nl-btn nl-btn--primary nl-new" type="button" onClick={() => void newNote()}><SquarePen size={16} />New note</button><h2>Folders</h2><button className={`nl-folder ${folder === 'all' ? 'nl-folder--active' : ''}`} type="button" aria-pressed={folder === 'all'} onClick={() => setFolder('all')}><FileText size={16} /><span>{compactEditor ? 'All' : 'All notes'}</span><small>{notes.length}</small></button>{notes.some((note) => !note.folder) && <button className={`nl-folder ${folder === 'unfiled' ? 'nl-folder--active' : ''}`} type="button" aria-pressed={folder === 'unfiled'} onClick={() => setFolder('unfiled')}><Folder size={16} style={{ color: folder === 'unfiled' ? undefined : '#4F4A56' }} /><span>Unfiled</span><small>{notes.filter((note) => !note.folder).length}</small></button>}{folders.map((name) => <button className={`nl-folder ${folder === `folder:${name}` ? 'nl-folder--active' : ''}`} key={name} type="button" aria-pressed={folder === `folder:${name}`} onClick={() => setFolder(`folder:${name}`)}><Folder size={16} style={{ color: folder === `folder:${name}` ? undefined : orgColor(name) }} /><span>{name}</span><small>{notes.filter((note) => note.folder === name).length}</small></button>)}{tags.length > 0 && <><h2 className="nl-tags-title">Tags</h2><div className="nl-tags">{tags.map((name) => <button key={name} type="button" aria-pressed={tag === name} style={{ color: orgColor(name), background: `${orgColor(name)}1A` }} onClick={() => setTag(tag === name ? null : name)}>#{name}<small>{notes.filter((note) => (note.tags ?? []).includes(name)).length}</small></button>)}</div></>}</section><section className="nl-card nl-list"><button className="nl-btn nl-btn--primary nl-new-compact" type="button" onClick={() => void newNote()}><SquarePen size={15} />New note</button><label className="nl-search"><Search size={16} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search notes" aria-label="Search notes" /></label><div className="nl-list-head"><h2>{folder === 'all' ? 'All notes' : folder === 'unfiled' ? 'Unfiled' : folder.slice(7)}</h2><span>{visible.length}</span></div><div className="nl-note-list">{visible.map((note) => <button key={note.id} type="button" className={`nl-note ${note.id === selected?.id ? 'nl-note--active' : ''}`} onClick={() => openNote(note.id)}><span className="nl-note-body"><span className="nl-note-title"><span>{note.title || 'Untitled'}</span><small>{noteWhen(note.updated_at, '')}</small></span><p>{snippetOf(note.markdown_body)}</p><span className="nl-note-tags">{note.tags?.map((name) => <span key={name}>#{name}</span>)}</span></span></button>)}{collection.nextCursor && <button className="nl-btn" type="button" disabled={collection.refreshing} onClick={() => void collection.loadMore()}>Load more notes</button>}{visible.length === 0 && <span className="nl-muted">{query ? 'No matching notes.' : 'No notes match. Try another folder or search.'}</span>}</div></section>
      <NotesDetail notes={state} />
    </div>}
  </div>
}
