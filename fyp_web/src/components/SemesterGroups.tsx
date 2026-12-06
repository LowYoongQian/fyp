import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, ArrowRightLeft, CheckCircle2, Plus, Search, Trash2, Users, X } from 'lucide-react';
import { apiService } from '../services/api';
import type { AcademicSemester, GroupPreview, GroupRoster, LookupStaff, SemesterSetup, SetupClass, SetupRole } from '../services/api';
import { DialogShell } from './DialogShell';
import { LoadingRegion, ShimmerText } from './Shimmer';
import { useLookup } from '../hooks/useLookup';
import { swalChoose, swalConfirm, swalError, swalSuccess } from '../utils/swal';

const order = (group: string) => parseInt(group.slice(1)) || 0;
const detailOf = (caught: unknown, fallback: string) => {
  const detail = (caught as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
  return typeof detail === 'string' ? detail : fallback;
};
const LABEL: Record<SetupRole, string> = { Lecture: 'Lecture', Tutor: 'Tutorial', Practical: 'Practical' };
const BUTTON = 'inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2 py-1 text-[11px] font-semibold disabled:opacity-50 dark:border-slate-700';
type Tab = 'courses' | 'groups' | 'teaching' | 'readiness';
const TABS: { id: Tab; label: string }[] = [{ id: 'courses', label: 'Courses' }, { id: 'groups', label: 'Groups' }, { id: 'teaching', label: 'Teaching' }, { id: 'readiness', label: 'Readiness' }];

/** The badge on a semester card and in the dialog: Ready / n to finish while upcoming; Running / Not running once started. */
export function SetupBadge({ setup }: { setup?: AcademicSemester['setup'] }) {
  if (!setup) return null;
  const [text, look] = setup.state === 'ready' ? ['Ready', 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900 dark:text-emerald-200']
    : setup.state === 'incomplete' ? [`${setup.to_finish} to finish`, 'bg-amber-100 text-amber-800 dark:bg-amber-900 dark:text-amber-200']
    : setup.state === 'running' ? ['Running', 'bg-blue-100 text-blue-700 dark:bg-blue-900 dark:text-blue-200']
    : ['Not running — setup incomplete', 'bg-rose-100 text-rose-700 dark:bg-rose-900 dark:text-rose-200'];
  return <span data-setup-badge={setup.state} className={`inline-block rounded-full px-3 py-1 text-[10px] font-bold uppercase ${look}`}>{text}</span>;
}

/** One teaching cell's staff picker: search the staff list on the server, or choose "—" (this class is not offered). */
function StaffPicker({ label, current, disabled, onPick }: { label: string; current: SetupClass | undefined; disabled: boolean; onPick: (staff: LookupStaff | null) => void }) {
  const [open, setOpen] = useState(false);
  return <div className="relative">
    <button type="button" disabled={disabled} aria-label={`${label}: ${current?.lecturer_name ?? 'not offered'}`} aria-expanded={open} onClick={() => setOpen(value => !value)}
      className="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-left text-xs disabled:cursor-default disabled:opacity-80 dark:border-slate-700 dark:bg-slate-900">
      <span className="block font-semibold">{current?.lecturer_name ?? '—'}</span>
      {current && <span className="block text-[11px] text-slate-500" data-slot>{current.day} {current.start}–{current.end} · {current.room}</span>}
    </button>
    {open && <StaffMenu label={label} onClose={() => setOpen(false)} onPick={staff => { setOpen(false); onPick(staff); }} />}
  </div>;
}

function StaffMenu({ label, onClose, onPick }: { label: string; onClose: () => void; onPick: (staff: LookupStaff | null) => void }) {
  const lookup = useLookup<LookupStaff>('staff', {});
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { input.current?.focus(); }, []);
  return <div role="dialog" aria-label={`Choose the teacher for ${label}`} className="absolute left-0 right-0 z-50 mt-1 space-y-1 rounded-xl border border-slate-200 bg-white p-2 shadow-xl dark:border-slate-700 dark:bg-slate-900"
    onKeyDown={event => { if (event.key === 'Escape') onClose(); }}>
    <div className="relative"><Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
      <input ref={input} type="search" value={lookup.query} onChange={event => lookup.setQuery(event.target.value)} placeholder="Search staff" aria-label="Search staff"
        className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50 pl-7 pr-2 text-xs dark:border-slate-700 dark:bg-slate-800" /></div>
    <div className="max-h-48 overflow-y-auto">
      <button type="button" onClick={() => onPick(null)} className="w-full rounded-lg px-2 py-1.5 text-left text-xs hover:bg-slate-100 dark:hover:bg-slate-800">— Not offered</button>
      {lookup.items.map(staff => <button key={staff.id} type="button" onClick={() => onPick(staff)} className="w-full rounded-lg px-2 py-1.5 text-left text-xs hover:bg-blue-50 dark:hover:bg-blue-500/10">
        {staff.name} <span className="font-mono text-slate-500">{staff.staff_id}</span></button>)}
      {lookup.status === 'loading' && <p role="status" className="px-2 py-1.5 text-xs text-slate-500">Searching…</p>}
      {lookup.status === 'error' && <button type="button" onClick={lookup.retry} className="px-2 py-1.5 text-xs text-amber-700">Could not load. Try again</button>}
      {lookup.status === 'ready' && lookup.hasMore && <button type="button" onClick={lookup.loadMore} className="w-full px-2 py-1.5 text-xs font-bold text-brand-blue">Load more</button>}
    </div>
    <button type="button" onClick={onClose} className="w-full rounded-lg px-2 py-1 text-[11px] text-slate-500">Close</button>
  </div>;
}

/** Carry forward from a completed (ended) semester: preview, untick students who are not continuing, confirm (all or nothing). */
function CarryForward({ term, terms, disabled, onSaved }: { term: AcademicSemester; terms: AcademicSemester[]; disabled: boolean; onSaved: () => Promise<void> }) {
  const sources = terms.filter(item => item.programme_id === term.programme_id && item.id !== term.id && item.status === 'ended')
    .sort((a, b) => b.start_date.localeCompare(a.start_date));
  const [source, setSource] = useState(sources[0]?.id ?? '');
  const [plan, setPlan] = useState<GroupPreview | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const preview = async () => {
    setBusy('preview'); setError('');
    try {
      const answer = await apiService.adminPreviewGroups({ source_semester_id: source, target_semester_id: term.id });
      setPlan(answer); setChosen(new Set(answer.proposals.map(item => item.student_id)));
    } catch (caught) { setPlan(null); setError(detailOf(caught, 'The preview could not be loaded. Try again.')); }
    setBusy('');
  };
  const confirm = async () => {
    if (!plan?.fingerprint || busy) return;
    const rows = plan.proposals.filter(item => chosen.has(item.student_id)).map(item => ({ student_id: item.student_id, class_group: item.class_group }));
    const creating = plan.groups_to_create.filter(group => rows.some(row => row.class_group === group));
    if (!await swalConfirm(`Carry ${rows.length} student${rows.length === 1 ? '' : 's'} into ${term.name}?`,
      `${creating.length ? `Groups to be created: ${creating.join(', ')}. ` : 'No group is created. '}Each student is enrolled in every course of ${term.name} in their group. All or nothing: if anything changed since the preview, nothing is saved.`,
      'Carry forward')) return;
    setBusy('save'); setError('');
    try {
      const saved = await apiService.adminSaveGroups(term.id, { source_semester_id: source, fingerprint: plan.fingerprint, rows });
      void swalSuccess('Groups carried forward', `${saved.saved} placed${saved.groups_created.length ? `; created ${saved.groups_created.join(', ')}` : ''}.`);
      setPlan(null);
      await onSaved();
    } catch (caught) { setError(detailOf(caught, 'Nothing was saved. Preview again and retry.')); }
    setBusy('');
  };
  if (!sources.length) return <p className="text-xs text-slate-500">No earlier semester of this programme to carry groups from.</p>;
  return <section className="space-y-2 rounded-xl border border-slate-200 p-3 dark:border-slate-700" data-group-carry>
    <h4 className="flex items-center gap-2 text-xs font-bold"><Users className="h-4 w-4 text-brand-blue" />Carry forward from an earlier semester</h4>
    <p className="text-xs text-slate-500">Continuing students keep their group. New students are never placed automatically.</p>
    <div className="flex flex-wrap items-center gap-2">
      <select aria-label="Earlier semester" value={source} disabled={disabled || !!busy} onChange={event => { setSource(event.target.value); setPlan(null); }}
        className="rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs dark:border-slate-700 dark:bg-slate-900">
        {sources.map(item => <option key={item.id} value={item.id}>{item.name} ({item.start_date})</option>)}
      </select>
      <button type="button" disabled={disabled || !source || !!busy} onClick={() => void preview()} className={`${BUTTON} text-brand-blue`}>{busy === 'preview' ? 'Checking…' : plan ? 'Preview again' : 'Preview'}</button>
    </div>
    {error && <p role="alert" className="rounded-lg bg-rose-50 p-2 text-xs text-rose-700 dark:bg-rose-950/40 dark:text-rose-300">{error}</p>}
    {plan && <div className="space-y-2 text-xs">
      {plan.blocking.map(text => <p key={text} role="alert" className="flex items-start gap-2 text-rose-700"><AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />{text}</p>)}
      {plan.review.length > 0 && <div className="rounded-lg bg-amber-50 p-2 text-amber-900 dark:bg-amber-950/40 dark:text-amber-200" data-group-review>
        <p className="font-bold">Not carried — place by hand if needed ({plan.review.length})</p>
        <ul>{plan.review.map(item => <li key={item.student_id}><span className="font-mono">{item.student_code}</span> {item.name}: {item.reason}</li>)}</ul></div>}
      {plan.proposals.length > 0 && <ul className="max-h-56 space-y-0.5 overflow-y-auto">{[...plan.proposals].sort((a, b) => order(a.class_group) - order(b.class_group)).map(item =>
        <li key={item.student_id}><label className="flex items-center gap-2"><input type="checkbox" checked={chosen.has(item.student_id)} disabled={!!busy}
          onChange={event => setChosen(previous => { const next = new Set(previous); if (event.target.checked) next.add(item.student_id); else next.delete(item.student_id); return next; })} />
          <span className="font-mono font-bold">{item.class_group}</span><span className="font-mono">{item.student_code}</span>{item.name}</label></li>)}</ul>}
      {!plan.blocking.length && !plan.proposals.length && <p className="text-slate-500">Nobody to carry forward.</p>}
      <button type="button" disabled={!!busy || !!plan.blocking.length || !chosen.size} onClick={() => void confirm()}
        className="rounded-lg bg-brand-blue px-3 py-2 text-xs font-bold text-white disabled:opacity-50">{busy === 'save' ? 'Saving…' : `Carry ${chosen.size} student${chosen.size === 1 ? '' : 's'} forward`}</button>
    </div>}
  </section>;
}

/** A semester's setup: its courses, groups (members drive every enrolment), teaching per class, and readiness. Read-only once started. */
export function SemesterSetupDialog({ term, terms, onClose, onChanged }: { term: AcademicSemester; terms: AcademicSemester[]; onClose: () => void; onChanged: () => void }) {
  const [tab, setTab] = useState<Tab>('groups');
  const [setup, setSetup] = useState<SemesterSetup | null>(null);
  const [roster, setRoster] = useState<GroupRoster | null>(null);
  const [error, setError] = useState('');
  const [working, setWorking] = useState('');
  const [search, setSearch] = useState('');
  const fetchBoth = useCallback((signal?: AbortSignal) => Promise.all([apiService.adminSemesterSetup(term.id, signal), apiService.adminGroupRoster(term.id, signal)]), [term.id]);
  const show = ([nextSetup, nextRoster]: [SemesterSetup, GroupRoster]) => { setSetup(nextSetup); setRoster(nextRoster); setError(''); };
  const load = async () => {
    try { show(await fetchBoth()); } catch (caught) { setError(detailOf(caught, 'The setup could not be loaded.')); }
  };
  useEffect(() => {
    const controller = new AbortController();
    fetchBoth(controller.signal).then(show, caught => { if (!controller.signal.aborted) setError(detailOf(caught, 'The setup could not be loaded.')); });
    return () => controller.abort();
  }, [fetchBoth]);

  const readOnly = !setup || setup.read_only;
  /** Run one change, then reload the setup; the parent list refreshes its badge too. */
  const act = async (key: string, work: () => Promise<unknown>, failed: string) => {
    if (working) return;
    setWorking(key);
    try { await work(); onChanged(); } catch (caught) { void swalError(failed, detailOf(caught, 'Please try again.')); }
    setWorking('');
    await load();
  };
  const groupOptions = (except: string | null) => Object.fromEntries((roster?.groups ?? []).filter(item => item.group !== except)
    .map(item => [item.group, `${item.group} · ${item.count} of ${roster!.capacity}${item.count >= roster!.capacity ? ' (full)' : ''}`]));
  const place = async (person: { student_id: string; name: string }, current: string | null) => {
    const options = groupOptions(current);
    if (!Object.keys(options).length) { void swalError('No group to choose', 'Add a group first.'); return; }
    const to = await swalChoose(current ? `Move ${person.name}` : `Add ${person.name} to a group`,
      `${term.name}: the student is enrolled in every course of the semester in this group.`, options);
    if (to) await act(person.student_id, () => apiService.adminPlaceInGroup(term.id, person.student_id, to), 'Not saved');
  };
  const remove = async (person: { student_id: string; name: string }, group: string) => {
    if (await swalConfirm(`Remove ${person.name} from ${group}?`, `They leave ${term.name}: their enrolments in its courses are removed too.`, 'Remove', true))
      await act(person.student_id, () => apiService.adminRemoveFromGroup(term.id, person.student_id), 'Not removed');
  };
  const teach = async (course: SemesterSetup['courses'][number], role: SetupRole, group: string | null, staff: LookupStaff | null) => {
    const name = `${course.course_code} ${LABEL[role]}${group ? ` ${group}` : ''}`;
    await act(`${course.id}-${role}-${group}`, async () => {
      const result = await apiService.adminSetTeaching(term.id, { course_id: course.id, role, class_group: group, lecturer_id: staff ? String(staff.id) : null });
      if (result.changed) void swalSuccess(staff ? 'Teacher saved' : 'Class removed', staff && result.class ? `${name}: ${result.class.day} ${result.class.start}–${result.class.end} · ${result.class.room}` : name);
    }, 'Teaching not saved');
  };

  const needle = search.trim().toLowerCase();
  const unplaced = (roster?.unplaced ?? []).filter(person => !needle || `${person.student_code} ${person.name}`.toLowerCase().includes(needle));
  const groups = setup?.groups ?? [];
  return <DialogShell labelledBy="semester-setup-title" widthClass="max-w-4xl" onClose={onClose}>
    <div className="max-h-[85vh] space-y-4 overflow-y-auto p-6">
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-1"><h3 id="semester-setup-title" className="text-base font-bold">Setup · {term.name}</h3>
          <p className="text-xs text-slate-500">{term.start_date} – {term.end_date}. {readOnly && setup ? 'This semester has started, so its setup is read-only.' : 'Setup may change until the start date; on that date the semester runs only if it is ready.'}</p>
          {setup && <SetupBadge setup={setup.setup} />}</div>
        <button type="button" aria-label="Close" onClick={onClose} className="rounded-lg p-1 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"><X className="h-5 w-5" /></button>
      </div>
      <nav aria-label="Setup sections" className="flex flex-wrap gap-1 rounded-xl bg-slate-100/70 p-1 text-xs dark:bg-slate-800/60">
        {TABS.map(item => <button key={item.id} type="button" aria-current={tab === item.id ? 'page' : undefined} onClick={() => setTab(item.id)}
          className={`rounded-lg px-3 py-1.5 font-semibold ${tab === item.id ? 'bg-white shadow-sm dark:bg-slate-900' : 'text-slate-500'}`}>
          {item.label}{item.id === 'readiness' && setup && !setup.read_only ? ` (${setup.readiness.issues.length})` : ''}</button>)}
      </nav>
      {error && <p role="alert" className="rounded-xl bg-rose-50 p-3 text-xs text-rose-700 dark:bg-rose-950/40 dark:text-rose-300">{error}</p>}
      {(!setup || !roster) && !error && <LoadingRegion label="Loading setup…" className="space-y-2">{[0, 1].map(index => <ShimmerText key={index} height="h-16" className="rounded-xl" />)}</LoadingRegion>}

      {setup && roster && tab === 'courses' && <section className="space-y-2" aria-label="Courses">
        {!setup.courses.length && <p className="text-xs text-slate-500">No course yet. Add courses with Edit.</p>}
        {setup.courses.map(course => <p key={course.id} className="rounded-lg bg-slate-50 p-2 text-xs dark:bg-slate-800/60"><span className="font-mono font-bold text-brand-blue">{course.course_code}</span> {course.course_name} · {course.classes.length} class{course.classes.length === 1 ? '' : 'es'}</p>)}
        {!readOnly && <p className="text-xs text-slate-500">Add or remove courses with Edit; members of every group are enrolled in each course.</p>}
      </section>}

      {setup && roster && tab === 'groups' && <section className="space-y-3" aria-label="Groups">
        {!readOnly && <button type="button" disabled={!!working} onClick={() => void act('add-group', () => apiService.adminAddClassGroup(term.id), 'Group not added')} className={`${BUTTON} text-brand-blue`}><Plus className="h-3 w-3" />Add group</button>}
        {!roster.groups.length && <p className="text-xs text-slate-500">No groups yet.</p>}
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">{roster.groups.map(item => <section key={item.group} aria-label={`Group ${item.group}`} className="rounded-xl border border-slate-200 p-3 dark:border-slate-700">
          <p className="mb-2 flex items-center justify-between text-xs font-bold"><span className="font-mono">{item.group}</span>
            <span className="flex items-center gap-2"><span className={item.count >= roster.capacity ? 'text-amber-700' : 'text-slate-500'}>{item.count} of {roster.capacity}</span>
              {!readOnly && !item.count && <button type="button" disabled={!!working} aria-label={`Delete group ${item.group}`} onClick={() => void act(`delete-${item.group}`, () => apiService.adminDeleteClassGroup(term.id, item.group), 'Group not deleted')} className={`${BUTTON} text-rose-600`}><Trash2 className="h-3 w-3" /></button>}</span></p>
          <ul className="space-y-1">{item.members.map(member => <li key={member.student_id} className="flex items-center justify-between gap-2 text-xs">
            <span className="min-w-0 break-words"><span className="font-mono">{member.student_code}</span> {member.name}</span>
            {!readOnly && <span className="flex shrink-0 gap-1">
              <button type="button" disabled={!!working} onClick={() => void place(member, item.group)} className={`${BUTTON} text-brand-blue`} aria-label={`Move ${member.name}`}><ArrowRightLeft className="h-3 w-3" />Move</button>
              <button type="button" disabled={!!working} onClick={() => void remove(member, item.group)} className={`${BUTTON} text-rose-600`} aria-label={`Remove ${member.name} from ${item.group}`}><Trash2 className="h-3 w-3" />Remove</button>
            </span>}
          </li>)}</ul>
        </section>)}</div>
        {!readOnly && <section className="space-y-2 text-xs" aria-label="Students without a group">
          <p className="font-bold">Without a group in this semester ({roster.unplaced.length})</p>
          <div className="relative"><Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input type="search" value={search} onChange={event => setSearch(event.target.value)} placeholder="Search students (also those without a programme)" aria-label="Search students without a group"
              className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50 pl-7 pr-2 dark:border-slate-700 dark:bg-slate-800" /></div>
          <ul className="max-h-56 space-y-1 overflow-y-auto">{unplaced.map(person => <li key={person.student_id} className="flex items-center justify-between gap-2">
            <span><span className="font-mono">{person.student_code}</span> {person.name}{!person.has_programme && <span className="text-amber-700"> · no programme yet (placing sets it)</span>}</span>
            <button type="button" disabled={!!working} onClick={() => void place(person, null)} className={`${BUTTON} text-brand-blue`} aria-label={`Add ${person.name} to a group`}><Plus className="h-3 w-3" />Add to group</button>
          </li>)}</ul>
        </section>}
        {!readOnly && <CarryForward term={term} terms={terms} disabled={!!working} onSaved={async () => { onChanged(); await load(); }} />}
      </section>}

      {setup && roster && tab === 'teaching' && <section className="space-y-4" aria-label="Teaching">
        {!groups.length && !readOnly && <p className="text-xs text-amber-700">Add a group first: Tutorials and Practicals are per group.</p>}
        {setup.courses.map(course => {
          const cells: [SetupRole, string | null][] = [['Lecture', null], ...groups.map(item => ['Tutor', item.group] as [SetupRole, string]), ...groups.map(item => ['Practical', item.group] as [SetupRole, string])];
          return <div key={course.id} className="space-y-2 rounded-xl border border-slate-200 p-3 dark:border-slate-700" data-teaching-course={course.course_code}>
            <p className="text-xs font-bold"><span className="font-mono text-brand-blue">{course.course_code}</span> {course.course_name}</p>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">{cells.map(([role, group]) => {
              const current = course.classes.find(item => item.role === role && (item.class_group ?? null) === group);
              const label = `${course.course_code} ${LABEL[role]} ${group ?? 'All'}`;
              return <div key={`${role}-${group}`} className="space-y-1" data-teaching-cell={`${role}-${group ?? 'All'}`}>
                <p className="text-[11px] font-semibold text-slate-500">{LABEL[role]} {group ?? '(All)'}</p>
                <StaffPicker label={label} current={current} disabled={readOnly || !!working} onPick={staff => void teach(course, role, group, staff)} />
              </div>;
            })}</div>
          </div>;
        })}
      </section>}

      {setup && roster && tab === 'readiness' && <section className="space-y-2 text-xs" aria-label="Readiness">
        {setup.readiness.ready ? <p className="flex items-center gap-2 font-semibold text-emerald-700"><CheckCircle2 className="h-4 w-4" />Ready: on its start date this semester will run.</p>
          : <p className="font-semibold text-rose-700">Not ready: finish these before the start date, or the semester will not run.</p>}
        <ul className="space-y-1">{setup.readiness.issues.map((issue, index) => <li key={`${issue.code}-${index}`} className="flex gap-2 text-rose-700"><span className="font-mono font-bold">{issue.code}</span>{issue.message}</li>)}</ul>
        {setup.readiness.info.length > 0 && <ul className="space-y-1">{setup.readiness.info.map((issue, index) => <li key={`${issue.code}-${index}`} className="flex gap-2 text-slate-500"><span className="font-mono font-bold">{issue.code}</span>{issue.message}</li>)}</ul>}
      </section>}
    </div>
  </DialogShell>;
}
