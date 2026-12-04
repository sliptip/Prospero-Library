import { useEffect, useRef, useState } from 'react'
import type { ChangeEvent, FormEvent, ReactNode } from 'react'
import { ArrowLeft, Box, Download, ExternalLink, ImagePlus, Info, Pencil, Plus, RefreshCw, Trash2, X } from 'lucide-react'
import { Cover } from './Library'
import { api, compatiblePatchText, dateText, dlcLabel, fileLabel, json, languageList, localText, patchArchive, patchCacheNote, patchFirmwareText, patchLabel, russianSupport, sizeText, unknown } from './model'
import type { ArtCandidate, CustomLocalization, Dlc, Game, GameAbout, LocalPackage, PatchInfo, Platform, StoreDlc, StoreMatch } from './model'

export function Dialog({ title, close, children, wide = false }: { title: string; close: () => void; children: ReactNode; wide?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => { if (dialog.open) dialog.close() }
  }, [])
  return <dialog ref={ref} className={wide ? 'dialog wide-dialog' : 'dialog'} aria-label={title}
    onCancel={event => { event.preventDefault(); close() }}>
    <div className="dialog-header"><h2>{title}</h2><button className="icon-button" aria-label="Закрыть" onClick={close}><X size={21} /></button></div>
    {children}
  </dialog>
}

const blankDlc: Dlc = { name: '', description: null, content_id: null, status: 'included' }
const blankLocalization: CustomLocalization = { source: null, interface: null, subtitles: null, audio: null }
const customLanguageFields = [
  ['interface', 'Языки интерфейса'], ['subtitles', 'Языки субтитров'], ['audio', 'Языки озвучки'],
] as const
const enumBool = (value?: boolean | null) => value === true ? 'yes' : value === false ? 'no' : ''
const optionalBool = (value: string) => value === '' ? null : value === 'yes'
const languageOption = (value: boolean | null) => value === null ? 'Не указано' : value ? 'Авто · Есть' : 'Авто · Нет'

function storeDlcName(item: StoreDlc) {
  return item.kind === 'edition' ? 'Бонусы ' + item.name : item.name
}

function matchesStoreDlc(item: Dlc, candidate: StoreDlc) {
  if (candidate.content_id && item.content_id)
    return item.content_id === candidate.content_id || item.content_id === candidate.id
  const name = item.name.trim().toLocaleLowerCase()
  return name === storeDlcName(candidate).toLocaleLowerCase() ||
    (candidate.kind === 'edition' && name.replace(/ dlc$/, '') === candidate.name.toLocaleLowerCase())
}

export function GameEditor({ game, close, save }: { game?: Game; close: () => void; save: (game: Game) => void }) {
  const [platform, setPlatform] = useState<Platform>(game?.platform || 'PS5')
  const [editPackage, setEditPackage] = useState(false)
  const savedFields = {
    title: game?.title ?? '', title_id: game?.title_id ?? '', version: game?.version ?? '',
    firmware: game?.firmware ?? '', size_bytes: String(game?.size_bytes ?? ''),
  }
  const [fields, setFields] = useState(savedFields)
  const [dlc, setDlc] = useState<Dlc[]>(game?.dlc || [])
  const localDlcFiles = new Map<string, LocalPackage>()
  for (const file of game?.local_packages || []) {
    if (file.kind !== 'dlc' || !file.content_id) continue
    const known = localDlcFiles.get(file.content_id)
    if (!known || (known.file_state === 'offline' && file.file_state === 'online')) localDlcFiles.set(file.content_id, file)
  }
  const newDlcName = useRef<HTMLInputElement>(null)
  const focusNewDlc = useRef(false)
  const [storeDlc, setStoreDlc] = useState<StoreDlc[] | null>(null)
  const storeResults = useRef<HTMLDivElement>(null)
  const [storeError, setStoreError] = useState('')
  const [storeLoading, setStoreLoading] = useState(false)
  const [addingDlc, setAddingDlc] = useState<string | null>(null)
  const [custom, setCustom] = useState<CustomLocalization[]>(game?.custom_localizations || [])
  const [ruText, setRuText] = useState(enumBool(game?.ru_text))
  const [ruAudio, setRuAudio] = useState(enumBool(game?.ru_audio))
  const [localizationSource, setLocalizationSource] = useState(game?.localization_source || '')
  const store = game?.official_localization
  const automatic = russianSupport(store)
  const russian = russianSupport(store, custom, optionalBool(ruText), optionalBool(ruAudio))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const locked = (name: string) => !editPackage && !!game?.package_fields.includes(name)
  const shownPlatform = game && locked('platform') ? game.platform : platform
  const input = (name: keyof typeof fields) => ({
    name,
    value: locked(name) ? savedFields[name] : fields[name],
    readOnly: locked(name),
    onChange: (event: ChangeEvent<HTMLInputElement>) => setFields({ ...fields, [name]: event.target.value }),
  })

  useEffect(() => {
    if (!focusNewDlc.current) return
    focusNewDlc.current = false
    newDlcName.current?.focus()
  }, [dlc.length])

  useEffect(() => {
    if (document.activeElement?.closest('.dlc-form')) return
    storeResults.current?.querySelector('p[role="status"], li')?.scrollIntoView({ block: 'nearest' })
  }, [storeDlc, storeError])

  function addDlc() {
    focusNewDlc.current = true
    setDlc(items => [...items, { ...blankDlc }])
  }

  function updateLocalization(index: number, key: keyof CustomLocalization, value: string) {
    setCustom(groups => groups.map((group, i) => i === index ? { ...group, [key]: value } : group))
  }

  async function findDlc() {
    if (!game) return
    setStoreLoading(true)
    setStoreError('')
    try { setStoreDlc(await api<StoreDlc[]>(`/games/${game.id}/store-dlc`)) }
    catch (failure) { setStoreError((failure as Error).message) }
    finally { setStoreLoading(false) }
  }

  async function addStoreDlc(item: StoreDlc, refreshDescription = false) {
    setStoreError('')
    setAddingDlc(item.id)
    let description = item.description
    if (item.content_id && !description) {
      const url = '/store-dlc/' + encodeURIComponent(item.id) + '?locale=' + encodeURIComponent(item.locale)
      const details = await api<{ description: string | null }>(url).catch(() => null)
      description = details?.description ?? null
    }
    if (refreshDescription && !description) {
      setStoreError('Не удалось загрузить описание из PlayStation Store')
      setAddingDlc(null)
      return
    }
    setDlc(items => {
      const existing = items.find(row => matchesStoreDlc(row, item))
      if (existing) return items.map(row => row === existing ? {
        ...row, description: item.kind === 'edition' || refreshDescription ? description : row.description || description,
        content_id: item.content_id || row.content_id,
      } : row)
      if (refreshDescription || items.length >= 100) return items
      return [...items, { ...blankDlc, name: storeDlcName(item), description, content_id: item.content_id }]
    })
    setAddingDlc(null)
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (addingDlc) return
    setError('')
    setBusy(true)
    const data = new FormData(event.currentTarget)
    const value = (key: string) => String(data.get(key) || '').trim() || null
    const body = {
      title: value('title'), platform: shownPlatform, title_id: value('title_id')?.toUpperCase(),
      edit_pkg_fields: game?.package_identity ? editPackage : undefined,
      version: value('version'), firmware: value('firmware'), edition: value('edition'),
      size_bytes: value('size_bytes') ? Number(value('size_bytes')) : null, release_date: value('release_date'),
      ru_text: optionalBool(ruText), ru_audio: optionalBool(ruAudio), text_languages: value('text_languages'),
      audio_languages: value('audio_languages'),
      localization_source: localizationSource.trim() || null,
      custom_localizations: custom,
      notes: value('notes'),
      dlc: dlc.map(item => ({ ...item, name: item.name.trim(), description: item.description?.trim() || null })),
    }
    try { save(await api<Game>(game ? '/games/' + game.id : '/games', json(game ? 'PUT' : 'POST', body))) }
    catch (failure) { setError(String((failure as Error).message)) }
    finally { setBusy(false) }
  }
  return <Dialog title={game ? 'Редактировать карточку' : 'Добавить игру'} close={busy ? () => {} : close} wide>
    <form onSubmit={submit}>
      <div className="dialog-body form-grid">
        {game?.package_identity && <div className="span-two package-editor">
          <label className="check-label"><input type="checkbox" checked={editPackage}
            onChange={event => setEditPackage(event.target.checked)} />Разрешить редактирование полей из PKG</label>
          {editPackage && <p className="muted">Для сканирования и проверки патчей используется Title ID из PKG — {game.package_identity.title_id}.</p>}
        </div>}
        <label className="field span-two">Название<input {...input('title')} required maxLength={256} /></label>
        <label className="field">Платформа<select value={shownPlatform} disabled={!!game && (!game.package_identity || locked('platform'))}
          onChange={event => setPlatform(event.target.value as Platform)}>
          <option>PS5</option><option>PS4</option>
        </select></label>
        <label className="field">Title ID<input {...input('title_id')} required readOnly={!!game && (!game.package_identity || locked('title_id'))}
          minLength={9} maxLength={9} placeholder={shownPlatform === 'PS5' ? 'PPSA00000' : 'CUSA00000'} /></label>
        <label className="field">Издание<input name="edition" maxLength={256} defaultValue={game?.edition || ''} /></label>
        <label className="field">Дата выхода<input type="date" name="release_date" defaultValue={game?.release_date || ''} /></label>
        <label className="field">{shownPlatform === 'PS4' ? 'Версия основной игры' : 'Версия в коллекции'}
          <input {...input('version')} placeholder={shownPlatform === 'PS5' ? '01.000.000' : '01.00'} /></label>
        <label className="field">Требуемая прошивка игры<input {...input('firmware')} placeholder="13.40" /></label>
        <label className="field">Размер в байтах<input {...input('size_bytes')} type="number" min="1" step="1" /></label>
        <span />
        {([
          ['Русский текст', ruText, setRuText, automatic.ruText], ['Русская озвучка', ruAudio, setRuAudio, automatic.ruAudio],
        ] as const).map(([label, value, change, detected]) => <label key={label} className="field">{label}
          <select value={value} onChange={event => change(event.target.value)}>
            <option value="">{languageOption(detected)}</option><option value="yes">Есть</option><option value="no">Нет</option>
          </select>
        </label>)}
        <label className="field">Языки интерфейса и субтитров<input name="text_languages" maxLength={512}
          defaultValue={game?.text_languages || ''} placeholder={languageList(store?.screen)} /></label>
        <label className="field">Языки озвучки<input name="audio_languages" maxLength={512}
          defaultValue={game?.audio_languages || ''} placeholder={languageList(store?.audio)} /></label>
        {(russian.ruText || russian.ruAudio) && <label className="field span-two">Источник русификации
          <input maxLength={512} value={localizationSource} placeholder={russian.source || undefined}
            onChange={event => setLocalizationSource(event.target.value)} />
        </label>}
        <div className="span-two localization-editor">
          <div className="section-heading"><h3>Дополнительные локализации</h3>
            <button className="button outlined compact" type="button" onClick={() => setCustom([...custom, { ...blankLocalization }])}>
              <Plus size={15} /> Добавить локализацию
            </button>
          </div>
          {custom.map((group, index) => <div className="localization-form" key={index}>
            <div className="section-heading">
              <label className="field">Название или автор<input maxLength={512} value={group.source || ''}
                placeholder="Например, команда перевода" onChange={event => updateLocalization(index, 'source', event.target.value)} /></label>
              <button className="icon-button" type="button" aria-label="Удалить локализацию"
                onClick={() => setCustom(custom.filter((_, i) => i !== index))}><X size={18} /></button>
            </div>
            {customLanguageFields.map(([key, label]) => <label className="field" key={key}>{label}
              <input maxLength={512} value={group[key] || ''} placeholder="Через запятую"
                onChange={event => updateLocalization(index, key, event.target.value)} />
            </label>)}
          </div>)}
        </div>
        <div className="span-two dlc-editor">
          <h3>Дополнения</h3>
          {dlc.map((item, index) => <div className="dlc-form" key={index}>
            <label className="field">Название DLC<input ref={index === dlc.length - 1 ? newDlcName : null}
              value={item.name} required maxLength={256}
              onChange={event => setDlc(dlc.map((other, i) => i === index ? { ...other, name: event.target.value } : other))} /></label>
            <label className="field">Статус DLC<select value={item.status} onChange={event => setDlc(dlc.map((other, i) =>
              i === index ? { ...other, status: event.target.value as Dlc['status'] } : other))}>
              {item.status === 'unknown' && <option value="unknown" disabled>Выбери статус</option>}
              {Object.entries(dlcLabel).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select></label>
            <button className="icon-button" type="button" title="Удалить строку DLC" aria-label="Удалить строку DLC"
              onClick={() => setDlc(dlc.filter((_, i) => i !== index))}><X size={18} /></button>
            <label className="field span-two">Описание<textarea rows={2} value={item.description || ''}
              onChange={event => setDlc(dlc.map((other, i) => i === index ? { ...other, description: event.target.value } : other))} /></label>
            {localDlcFiles.size > 0 && <label className="field span-two">Связать с локальным PKG
              <select value={item.content_id || ''} disabled={busy || !!addingDlc} onChange={event => {
                const contentId = event.target.value || null
                setDlc(items => items.map((row, i) => i === index ? { ...row, content_id: contentId } : row))
              }}>
                <option value="">Без привязки</option>
                {item.content_id && !localDlcFiles.has(item.content_id) && <option value={item.content_id}>Текущая привязка</option>}
                {[...localDlcFiles].filter(([id]) => id === item.content_id || !dlc.some(row => row.content_id === id))
                  .map(([id, file]) => <option key={id} value={id}>{file.relpath.split('/').at(-1)}</option>)}
              </select>
            </label>}
          </div>)}
          <div className="button-row dlc-actions">
            {game?.content_id && <button className="button outlined compact" type="button"
              onClick={() => storeDlc ? setStoreDlc(null) : void findDlc()} disabled={storeLoading || !!addingDlc}
              aria-expanded={storeDlc !== null}>
              {storeLoading ? 'Ищу…' : storeDlc ? 'Скрыть результаты' : 'Найти в магазине'}
            </button>}
            <button className="button outlined compact" type="button" onClick={addDlc}
              disabled={dlc.length >= 100 || !!addingDlc}><Plus size={15} /> Добавить DLC</button>
          </div>
          <div ref={storeResults}>
            {storeError && <p className="muted note" role="status">{storeError}</p>}
            {storeDlc?.length === 0 && <p className="muted note" role="status">Магазин не показал дополнений или состава изданий для этой игры.</p>}
            {!!storeDlc?.length && <ul className="store-dlc-list" aria-label="Результаты PlayStation Store">
              {storeDlc.map(item => {
                const existing = dlc.find(row => matchesStoreDlc(row, item))
                const replaceEdition = !!existing && item.kind === 'edition' && item.description !== existing.description
                const refreshDescription = !!existing?.content_id && item.kind === 'dlc' && !!item.content_id
                const canFill = !!existing && ((!existing.content_id && !!item.content_id) || replaceEdition)
                const action = refreshDescription ? 'Обновить описание' : replaceEdition ? 'Вставить состав'
                  : canFill ? 'Заполнить' : existing ? 'В карточке' : 'Добавить'
                return <li key={item.kind + item.id}>
                  <div><small className="muted">{item.kind === 'edition' ? 'Состав издания' : 'DLC'}</small>
                    <strong>{item.name}</strong>
                    {item.description && <p>{item.description}</p>}</div>
                  <button type="button" className="text-button" aria-label={action + ' ' + item.name}
                    disabled={!!addingDlc || (existing ? !canFill && !refreshDescription : dlc.length >= 100)}
                    onClick={() => void addStoreDlc(item, refreshDescription)}>
                    {addingDlc === item.id ? 'Загружаю…' : action}
                  </button>
                </li>
              })}
            </ul>}
          </div>
        </div>
        <label className="field span-two">Примечания<textarea name="notes" rows={3} maxLength={12000} defaultValue={game?.notes || ''} /></label>
        {error && <p className="error span-two" role="alert">{error}</p>}
      </div>
      <div className="dialog-footer"><button type="button" disabled={busy} className="button outlined" onClick={close}>Отмена</button>
        <button className="button primary" disabled={busy || !!addingDlc}>{busy ? 'Сохраняю…' : 'Сохранить'}</button></div>
    </form>
  </Dialog>
}

function Meta({ name, children, className = '', title }: { name: string; children: ReactNode; className?: string; title?: string }) {
  return <div><dt>{name}</dt><dd className={className} title={title}>{children || unknown}</dd></div>
}

export function CompatiblePatch({ patch }: { patch: PatchInfo }) {
  const text = compatiblePatchText(patch)
  return text && <Meta name={'Совместимый патч · ' + patch.target} className="mono">{text}</Meta>
}

export function LatestPatchDate({ patch }: { patch: PatchInfo }) {
  if (!patch.latest) return null
  const value = patch.latest_date
  const label = value?.kind === 'archived' ? 'Добавлен в PP'
    : value?.kind === 'created' ? 'Дата создания пакета патча' : 'Дата выхода патча'
  return <Meta name={label}>{dateText(value?.date)}</Meta>
}

export function ManualPatchDetails({ patch }: { patch: PatchInfo }) {
  const manual = patch.manual
  if (!manual) return null
  return <>
    <Meta name={patch.manual_active ? 'Версия для сравнения · Вручную' : 'Версия патча · Вручную'} className="mono">
      {manual.version}
    </Meta>
    {manual.firmware && <Meta name="Прошивка патча · Вручную" className="mono" title={manual.firmware}>
      {patchFirmwareText(manual.firmware)}
    </Meta>}
  </>
}

function ManualPatchDialog({ game, close, saved }: { game: Game; close: () => void; saved: (game: Game) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const manual = game.patch.manual
  const pattern = '[0-9]{1,4}([.][0-9]{1,4}){1,3}'
  const cancel = () => { if (!busy) close() }

  async function save(version: string | null, firmware: string | null) {
    setBusy(true)
    setError('')
    try {
      const updated = await api<Game>(`/games/${game.id}/manual-patch`, json('PUT', { version, firmware }))
      saved(updated)
      close()
    } catch (failure) {
      setError((failure as Error).message)
    } finally {
      setBusy(false)
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    void save(String(data.get('version')).trim(), String(data.get('firmware')).trim() || null)
  }

  return <Dialog title={manual ? 'Изменить ручной патч' : 'Указать патч вручную'} close={cancel}>
    <form onSubmit={submit}>
      <div className="dialog-body">
        <div className="form-grid">
          <label className="field">Версия патча
            <input name="version" required pattern={pattern} maxLength={19} defaultValue={manual?.version}
              placeholder={game.platform === 'PS5' ? '01.002.000' : '01.02'} disabled={busy} />
          </label>
          <label className="field">Требуемая прошивка
            <input name="firmware" pattern={pattern} maxLength={19} defaultValue={manual?.firmware ?? ''}
              placeholder="Необязательно" disabled={busy} />
          </label>
        </div>
        {error && <p className="error" role="alert">{error}</p>}
      </div>
      <div className="dialog-footer manual-patch-footer">
        {manual && <button type="button" className="text-button" disabled={busy} onClick={() => void save(null, null)}>
          Удалить ручную запись
        </button>}
        <button type="button" className="button outlined" disabled={busy} onClick={cancel}>Отмена</button>
        <button type="submit" className="button primary" disabled={busy}>{busy ? 'Сохраняю…' : 'Сохранить'}</button>
      </div>
    </form>
  </Dialog>
}

function PackageFile({ item, forget }: { item: LocalPackage; forget?: () => void }) {
  return <p className="package-file" title={item.relpath}>
    <span>{item.relpath.split('/').at(-1)}</span>
    <span>{sizeText(item.size_bytes)} · {fileLabel[item.file_state]}</span>
    {forget && <button type="button" className="text-button" onClick={forget}>Убрать запись</button>}
  </p>
}

function ForgetDlcDialog({ game, item, close, saved }: {
  game: Game; item: LocalPackage; close: () => void; saved: (game: Game) => void;
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const cancel = () => { if (!busy) close() }

  async function forget() {
    setBusy(true)
    setError('')
    try {
      const updated = await api<Game>(`/games/${game.id}/local-dlc`, json('DELETE', { root_id: item.root_id, relpath: item.relpath }))
      saved(updated)
      close()
    } catch (failure) {
      setError((failure as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <Dialog title="Убрать запись о PKG" close={cancel}>
    <div className="dialog-body">
      <p className="notes">{item.file_path || item.relpath}</p>
      <p className="muted">Из каталога будет убрана только запись об этом пути.</p>
      {error && <p className="error" role="alert">{error}</p>}
    </div>
    <div className="dialog-footer">
      <button className="button outlined" onClick={cancel} disabled={busy}>Отмена</button>
      <button className="button primary" onClick={() => void forget()} disabled={busy}>Убрать запись</button>
    </div>
  </Dialog>
}

function DiskFile({ label, status, path, details }: {
  label?: string; status: Game['file_state']; path: string | null; details?: string;
}) {
  return <div className="disk-file">
    {label && <strong>{label}</strong>}
    <span>{fileLabel[status]}{details && ' · ' + details}</span>
    {path && <code>{path}</code>}
  </div>
}

type AboutState = { status: 'loading' } | { status: 'ready'; game: GameAbout | null }
  | { status: 'error'; message: string } | { status: 'choice'; options: StoreMatch[] }
type StoreEditions = { match_options: StoreMatch[]; current_product: string | null }
type EditionPicker = { status: 'loading' } | { status: 'error'; message: string }
  | { status: 'ready'; editions: StoreEditions }

function AboutGameDialog({ about, close, retry, loadEditions, choose }: {
  about: AboutState; close: () => void; retry: () => void;
  loadEditions: () => Promise<StoreEditions>; choose: (id: string) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [picker, setPicker] = useState<EditionPicker | null>(null)
  const editions = picker?.status === 'ready' ? picker.editions : null
  const options = editions?.match_options ?? (about.status === 'choice' ? about.options : null)

  async function openPicker() {
    setPicker({ status: 'loading' })
    try { setPicker({ status: 'ready', editions: await loadEditions() }) }
    catch (failure) { setPicker({ status: 'error', message: (failure as Error).message }) }
  }

  async function select(productId: string) {
    setBusy(true)
    setError('')
    try {
      await choose(productId)
      setPicker(null)
    }
    catch (failure) { setError((failure as Error).message) }
    finally { setBusy(false) }
  }
  return <Dialog title="Об игре" close={() => { if (!busy) close() }} wide>
    <div className="dialog-body about-game-body">
      {picker?.status === 'loading' && <p className="muted" role="status">Ищу издания в PlayStation Store…</p>}
      {picker?.status === 'error' && <div className="section-heading">
        <p className="muted" role="alert">{picker.message}</p>
        <button className="text-button" onClick={() => void openPicker()}>Повторить</button>
      </div>}
      {!picker && about.status === 'loading' && <p className="muted" role="status">Загружаю описание…</p>}
      {!picker && about.status === 'error' && <div className="section-heading">
        <p className="muted" role="status">{about.message}</p>
        <button className="text-button" onClick={retry}>Повторить</button>
      </div>}
      {options?.length === 0 && <p className="muted">Не удалось найти издания в PlayStation Store.</p>}
      {!!options?.length && <>
        <p className="muted">Выбери карточку PlayStation Store для этой игры.</p>
        <ul className="store-dlc-list" aria-label="Карточки PlayStation Store">
          {options.map(option => <li key={option.id}>
            <div><strong>{option.name}</strong><p>{option.platform} · {option.id}</p></div>
            {option.id === editions?.current_product ? <small className="muted">Выбрано</small>
              : <button type="button" className="text-button" disabled={busy}
                aria-label={'Выбрать ' + option.name + ' ' + option.id}
                onClick={() => void select(option.id)}>Выбрать</button>}
          </li>)}
        </ul>
        {busy && <p className="muted" role="status">Проверяю карточку…</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </>}
      {!picker && about.status === 'ready' && <>
        {about.game?.description ? <>
          {about.game.language === 'en' && <p className="muted about-game-language">Описание на английском</p>}
          <p className="about-game-description" lang={about.game.language}>{about.game.description}</p>
        </> : <p className="muted">Не удалось найти описание в PlayStation Store.</p>}
        {about.game?.url?.startsWith('https://store.playstation.com/') && <a href={about.game.url} target="_blank" rel="noreferrer" className="text-button note">
          PlayStation Store <ExternalLink size={13} />
        </a>}
      </>}
    </div>
    {(picker || about.status === 'ready' || about.status === 'error') && <div className="dialog-footer">
      {picker ? <button type="button" className="button outlined" disabled={busy || picker.status === 'loading'}
        onClick={() => { setPicker(null); setError('') }}>Назад к описанию</button>
        : <button type="button" className="button outlined" onClick={() => void openPicker()}><Pencil size={15} /> Сменить издание</button>}
    </div>}
  </Dialog>
}

export function GamePage({ game, back, edit, art, updates, updating, removed, onStoreDetails, onManualPatch, onLocalDlc }: {
  game: Game; back: () => void; edit: () => void; art: () => void; updates: () => void; updating: boolean; removed: () => void;
  onStoreDetails: (id: number, contentId: string, details: GameAbout) => void;
  onManualPatch: (game: Game) => void;
  onLocalDlc: (game: Game) => void;
}) {
  const [remove, setRemove] = useState(false)
  const [showManualPatch, setShowManualPatch] = useState(false)
  const [forgetDlc, setForgetDlc] = useState<LocalPackage | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [showAbout, setShowAbout] = useState(false)
  const [about, setAbout] = useState<AboutState>({ status: 'loading' })
  const [aboutAttempt, setAboutAttempt] = useState(0)
  const store = about.status === 'ready' ? about.game : null
  const release = game.release_date || store?.release_date || game.store_release_date
  const languages = game.official_localization
  const russian = russianSupport(languages, game.custom_localizations, game.ru_text, game.ru_audio)
  const source = (russian.ruText || russian.ruAudio) && (game.localization_source || russian.source)
  const localPatches = game.local_packages.filter(item => item.kind === 'patch')
  const localDlc = game.local_packages.filter(item => item.kind === 'dlc')
  const listedDlc = game.dlc.map(item => ({
    title: item.name, description: item.description, label: item.status === 'unknown' ? null : dlcLabel[item.status],
    files: localDlc.filter(file => file.content_id && file.content_id === item.content_id),
  }))
  const unlistedDlc = localDlc.filter(file => !file.content_id || !game.dlc.some(item => item.content_id === file.content_id))
  const byContent = new Map<string, LocalPackage[]>()
  for (const file of unlistedDlc) {
    const key = file.content_id || file.relpath
    const copies = byContent.get(key)
    if (copies) copies.push(file)
    else byContent.set(key, [file])
  }
  const dlc = [...listedDlc, ...[...byContent.values()].map(files => ({
    title: files[0].title, description: null, label: 'PKG', files,
  }))]

  useEffect(() => {
    const { id, content_id: contentId } = game
    if (!contentId) {
      setAbout({ status: 'ready', game: null })
      return
    }
    const request = new AbortController()
    setAbout({ status: 'loading' })
    void api<GameAbout | { match_options: StoreMatch[] } | null>(`/games/${id}/about`, { signal: request.signal }).then(data => {
      if (request.signal.aborted) return
      if (data && 'match_options' in data) {
        setAbout({ status: 'choice', options: data.match_options })
        return
      }
      if (data) onStoreDetails(id, contentId, data)
      setAbout({ status: 'ready', game: data })
    }).catch(error => {
      if (!request.signal.aborted) setAbout({ status: 'error', message: String((error as Error).message) })
    })
    return () => request.abort()
  }, [game.id, game.content_id, aboutAttempt, onStoreDetails])

  async function chooseStoreProduct(productId: string) {
    if (!game.content_id) return
    const details = await api<GameAbout>(`/games/${game.id}/store-product`, json('PUT', { product_id: productId }))
    onStoreDetails(game.id, game.content_id, details)
    setAbout({ status: 'ready', game: details })
  }

  async function removeGame() {
    setBusy(true)
    setError('')
    try {
      await api('/games/' + game.id, { method: 'DELETE' })
      removed()
    } catch (failure) {
      setError((failure as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <>
    <button className="text-button back-link" onClick={back}><ArrowLeft size={17} /> К библиотеке</button>
    <section className="detail-hero">
      {game.background && <img className="hero-art" src={game.background} alt="" />}
      <div className="hero-gradient" />
      <div className="detail-title">
        <Cover game={game} />
        <div>
          <div className="detail-pills"><span className="platform">{game.platform}</span><span className="mono">{game.title_id}</span></div>
          <h1>{game.title}</h1>
          {game.edition && <p>{game.edition}</p>}
          <div className="detail-store-meta">
            {store?.genres.map(genre => <span className="store-genre" key={genre}>{genre}</span>)}
            {store?.publisher && <span>Издатель · <strong>{store.publisher}</strong></span>}
            {release && <span>Выход · <strong>{dateText(release)}</strong></span>}
            {store?.players && <span>Игроки · <strong>{store.players}</strong></span>}
          </div>
          <div className="detail-actions">
            <button className="button primary" onClick={edit}><Pencil size={16} /> Редактировать</button>
            <button className="button secondary" onClick={art}><ImagePlus size={17} /> Оформление</button>
            {game.content_id && <button className="button secondary" aria-haspopup="dialog" onClick={() => setShowAbout(true)}>
              <Info size={17} /> Об игре
            </button>}
          </div>
        </div>
      </div>
    </section>
    {showAbout && <AboutGameDialog about={about} close={() => setShowAbout(false)}
      loadEditions={() => api<StoreEditions>(`/games/${game.id}/store-product`)}
      retry={() => setAboutAttempt(value => value + 1)} choose={chooseStoreProduct} />}
    <div className="detail-grid">
      <section className="panel">
        <h2>Игра в коллекции</h2>
        <dl className="meta-grid">
          <Meta name={localPatches.length ? 'Версия основной игры' : 'Версия'} className="mono">{game.version}</Meta>
          {game.collection_version && game.collection_version !== game.version &&
            <Meta name="Версия с патчем в коллекции" className="mono">{game.collection_version}</Meta>}
          <Meta name="Требуемая прошивка" className="mono">{game.firmware}</Meta>
          <Meta name="Размер">{game.size_bytes != null ? sizeText(game.size_bytes) : unknown}</Meta>
          <Meta name="Добавлена">{dateText(game.added_at)}</Meta>
          <div className="disk-location span-two">
            <dt>На диске</dt>
            <dd>
              <DiskFile label={localPatches.length ? 'Файл игры' : undefined} status={game.file_state} path={game.file_path} />
              {localPatches.map((item, index) => <DiskFile key={index}
                label={item.version ? 'Файл патча · ' + item.version : 'Файл патча'}
                status={item.file_state} path={item.file_path || item.relpath}
                details={[sizeText(item.size_bytes), item.firmware && 'FW ' + patchFirmwareText(item.firmware)].filter(Boolean).join(' · ')} />)}
            </dd>
          </div>
        </dl>
      </section>
      <section className="panel">
        <div className="section-heading"><h2>Обновления</h2><button className="icon-button" aria-label="Проверить обновления этой игры" title="Проверить обновления этой игры"
          onClick={updates} disabled={updating}><RefreshCw size={17} /></button></div>
        <span className={'patch-status ' + game.patch.state}>{patchLabel[game.patch.state]}</span>
        <dl className="meta-grid">
          <Meta name="Последний официальный патч" className="mono">{game.patch.latest?.version}</Meta>
          <Meta name="Прошивка патча" className="mono" title={game.patch.latest?.firmware ?? undefined}>
            {patchFirmwareText(game.patch.latest?.firmware)}
          </Meta>
          <LatestPatchDate patch={game.patch} />
          <CompatiblePatch patch={game.patch} />
          <Meta name="Источник">{game.patch.latest?.source || game.patch.check?.source}</Meta>
          <ManualPatchDetails patch={game.patch} />
        </dl>
        {game.patch.cached && <p className="muted note">{patchCacheNote(game.patch)}</p>}
        {game.patch.check?.message && <p className="muted note">{game.patch.check.message}</p>}
        <div className="detail-actions">
          <a href={patchArchive(game)} target="_blank" rel="noreferrer" className="text-button">
            {(game.package_identity?.platform || game.platform) === 'PS5' ? 'ProsperoPatches' : 'OrbisPatches'} <ExternalLink size={13} />
          </a>
          <button className="text-button" aria-haspopup="dialog" onClick={() => setShowManualPatch(true)}>
            <Pencil size={13} /> {game.patch.manual ? 'Изменить ручной патч' : 'Указать патч вручную'}
          </button>
        </div>
      </section>
      {dlc.length > 0 && <section className="panel span-two">
        <h2>Дополнения <span className="count-badge">{dlc.length}</span></h2>
        <div className="dlc-list">{dlc.map((item, i) => <div className="dlc-row" key={i}>
          <div className="dlc-icon"><Box size={19} /></div>
          <div><strong>{item.title}</strong>{item.description && <p>{item.description}</p>}
            {item.files.map(file => <PackageFile key={file.root_id + ':' + file.relpath} item={file}
              forget={file.missing ? () => setForgetDlc(file) : undefined} />)}</div>
          {item.label && <span className="status-pill">{item.label}</span>}
        </div>)}</div>
      </section>}
      {!!game.patch.dlc_updates?.length && <section className="panel span-two">
        <details>
          <summary>Версии дополнений по данным Sony CDN</summary>
          <ul className="dlc-list">
            {game.patch.dlc_updates.map(update => <li className="dlc-row" key={update.content_id}>
              <div className="dlc-icon"><Box size={19} /></div>
              <div>
                <strong>{game.dlc.find(item => item.content_id === update.content_id)?.name || update.content_id}</strong>
                <p>Версия {update.version}{update.firmware && <> · Прошивка {patchFirmwareText(update.firmware)}</>}</p>
                {(update.metadata_ver || update.pfs_revision) && <p className="mono">
                  {[update.metadata_ver && 'metadata_ver ' + update.metadata_ver,
                    update.pfs_revision && 'pfs_revision ' + update.pfs_revision].filter(Boolean).join(' · ')}
                </p>}
              </div>
            </li>)}
          </ul>
        </details>
      </section>}
      <section className="panel">
        <h2>Локализация</h2>
        <dl className="meta-grid">
          <Meta name="Русский язык">{localText(russian.ruText, russian.ruAudio)}</Meta>
          {source && <Meta name="Источник русификации">{source}</Meta>}
          <Meta name="Интерфейс и субтитры">{game.text_languages || languageList(languages?.screen)}</Meta>
          <Meta name="Озвучка">{game.audio_languages || languageList(languages?.audio)}</Meta>
        </dl>
        {game.custom_localizations.map((group, index) => <div className="localization-group" key={index}>
          <h3>{group.source || 'Дополнительная локализация'}</h3>
          <dl className="meta-grid">{customLanguageFields.map(([key, label]) =>
            group[key] && <Meta key={key} name={label}>{group[key]}</Meta>)}</dl>
        </div>)}
      </section>
      <section className="panel"><h2>Примечания</h2><p className="notes">{game.notes || 'Пока пусто'}</p></section>
    </div>
    <button className="text-button remove-game" disabled={updating} onClick={() => setRemove(true)}>
      <Trash2 size={15} /> Удалить карточку
    </button>
    {showManualPatch && <ManualPatchDialog game={game} close={() => setShowManualPatch(false)} saved={onManualPatch} />}
    {forgetDlc && <ForgetDlcDialog game={game} item={forgetDlc} close={() => setForgetDlc(null)} saved={onLocalDlc} />}
    {remove && <Dialog title="Удалить карточку" close={() => { if (!busy) setRemove(false) }}>
      <div className="dialog-body">
        <p className="notes">{game.title}</p>
        <p className="muted">Из каталога будут удалены карточка и её примечания. Повторное сканирование может добавить игру заново.</p>
        {error && <p className="error" role="alert">{error}</p>}
      </div>
      <div className="dialog-footer">
        <button className="button outlined" disabled={busy} onClick={() => setRemove(false)}>Отмена</button>
        <button className="button primary" disabled={busy} onClick={() => void removeGame()}>Удалить из каталога</button>
      </div>
    </Dialog>}
  </>
}

export function ArtworkDialog({ game, close, save }: { game: Game; close: () => void; save: (game: Game) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [info, setInfo] = useState('')
  const [results, setResults] = useState<ArtCandidate[]>([])
  async function handle(task: () => Promise<void>) {
    setBusy(true)
    setError('')
    try { await task() }
    catch (failure) { setError((failure as Error).message) }
    finally { setBusy(false) }
  }
  const upload = (kind: string, file?: File) => {
    if (!file) return
    void handle(async () => {
      const form = new FormData()
      form.set('file', file)
      save(await api<Game>('/games/' + game.id + '/artwork?kind=' + kind, { method: 'POST', body: form }))
    })
  }
  return <Dialog title="Оформление карточки" close={busy ? () => {} : close} wide>
    <div className="dialog-body art-dialog">
      <div className="art-upload">
        <Cover game={game} />
        <div>
          <p className="muted">Текущая обложка · {game.cover_source || 'Нет изображения'}</p>
          <label className="field">Загрузить обложку<input type="file" accept="image/png,image/jpeg,image/webp" disabled={busy}
            onChange={event => upload('cover', event.target.files?.[0])} /></label>
          <label className="field">Загрузить фон<input type="file" accept="image/png,image/jpeg,image/webp" disabled={busy}
            onChange={event => upload('background', event.target.files?.[0])} /></label>
        </div>
      </div>
      <button className="button outlined" disabled={busy} onClick={() => void handle(async () => {
        const response = await api<{ items: ArtCandidate[]; issues: string[]; sources: Record<string, boolean> }>(
          '/games/' + game.id + '/artwork/search', { method: 'POST' })
        setResults(response.items)
        setInfo(response.issues.join('. ') || (response.items.length ? '' :
          response.sources.SteamGridDB ? 'Варианты не найдены.' : 'SteamGridDB можно подключить в настройках.'))
      })}><Download size={16} /> {busy ? 'Подождите…' : 'Найти варианты онлайн'}</button>
      {info && <p className="muted note" role="status">{info}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {results.length > 0 && <div className="art-results">{results.map(candidate => <button key={candidate.token} disabled={busy}
        onClick={() => void handle(async () => save(await api<Game>('/games/' + game.id + '/artwork/select',
          json('POST', { token: candidate.token }))))}>
        <img src={candidate.url} alt="" /><span>{candidate.title}</span><small>{candidate.source} · {candidate.kind === 'cover' ? 'Обложка' : 'Фон'}</small>
      </button>)}</div>}
    </div>
  </Dialog>
}
