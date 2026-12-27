// Paste into a bot's live Screen: Ctrl+V (Mac: ⌘V), and the buttons Paste and Type for phones. A plugin of Hermes's
// Webapp: `apply` puts it into Hermes's desktop-plugins folder, and every browser that opens the Webapp loads it from there.
//
// Hermes's viewer can take a text for the Screen, but cancels every key press over it. So the browser never comes to
// the point where it hands over the clipboard of the computer in front of you. This keeps the keys for pasting from
// the viewer until the browser has done that, gives the viewer the text, and then presses the keys on the Screen.
import { host } from '@hermes/plugin-sdk'

const SCREEN = '[data-holding] > [data-remote-screen]' // a Screen that you control; one that you only watch takes nothing
const MAC = /mac|iphone|ipad/i.test(navigator.platform)
const LIMIT = 256 * 1024 // bytes. For more, Hermes closes the connection to the Screen
const EVERYWHERE = ['Shift', 'Insert'] // pastes in Chrome as well as in a terminal
const [C, X, V, INSERT] = [67, 88, 86, 45] // key codes, because browsers go by them too, whatever the keyboard's language

// The newest copy wins, whether it was made on this computer or on the Screen. Nobody tells us about the ones on the
// Screen, so for each: the text that was last in this computer's clipboard, and what was copied there since. Only for one
// connection, so by its picture (canvas), because when the connection ends, the Screen loses what it was given.
const notes = new Map()
let waiting = null // the keys for pasting were pressed over a Screen, and the browser's `paste` event is still to come
let locks = {} // Caps Lock and Num Lock as they are here. The viewer sets the Screen's by them
const held = new Set() // Control and Shift, while they are down

const picture = screen => screen.querySelector('canvas')

function about(screen) {
  const canvas = picture(screen)
  if (!notes.has(canvas)) notes.set(canvas, { text: '', copied: '', given: false })
  return notes.get(canvas)
}

function onKey(event) {
  if (!event.isTrusted) return // pressed by press() below
  locks = { modifierCapsLock: event.getModifierState('CapsLock'), modifierNumLock: event.getModifierState('NumLock') }
  held[event.type === 'keydown' ? 'add' : 'delete'](event.code)
  const screen = event.target.closest?.(SCREEN)
  if (!screen || event.type !== 'keydown' || event.altKey) return

  const { keyCode, ctrlKey, shiftKey, metaKey } = event
  if (ctrlKey && [C, X, INSERT].includes(keyCode)) {
    about(screen).copied = keyCode === C && !shiftKey ? 'Ctrl+C' : 'surely' // in a terminal, Ctrl+C stops a program
  }
  const paste = MAC ? metaKey && keyCode === V : (ctrlKey && keyCode === V) || (shiftKey && !ctrlKey && keyCode === INSERT)
  if (!paste) return
  event.stopImmediatePropagation() // and no preventDefault(), so the browser goes on to its `paste` event
  const keys = MAC || keyCode === INSERT ? EVERYWHERE : shiftKey ? ['Control', 'Shift', 'V'] : ['Control', 'v']
  clearTimeout(waiting?.timer)
  waiting = { screen, keys, timer: setTimeout(() => { waiting = null; press(screen, keys) }, 300) } // if it doesn't
}

function onPaste(event) {
  const screen = waiting?.screen ?? document.activeElement?.closest(SCREEN) // or Paste in the browser's own menu
  if (!event.isTrusted || !screen) return
  event.stopImmediatePropagation()
  event.preventDefault()
  const keys = waiting?.keys ?? EVERYWHERE
  clearTimeout(waiting?.timer)
  waiting = null

  const text = event.clipboardData?.getData('text') ?? ''
  const before = about(screen)
  const older = text === before.text || before.copied === 'surely' || (before.copied && !keys.includes('Shift'))
  if (text && !older && !give(screen, text)) return
  if (text) before.text = text
  press(screen, keys)
}

/** Put a text into the Screen's clipboard, by the viewer's own way. Returns whether that worked. */
function give(screen, text) {
  let problem = ''
  if (new Blob([text.replace(/\r?\n/g, '\r\n')]).size >= LIMIT) {
    problem = 'That is too long for the Screen. It takes up to 256 KB at a time.'
  } else {
    const event = Object.assign(new Event('paste', { cancelable: true }), { clipboardData: { getData: () => text } })
    if (screen.dispatchEvent(event)) problem = 'The Screen did not take that. Press its Reconnect button and try again.'
  }
  if (problem) host.notify({ kind: 'error', message: problem })
  else Object.assign(about(screen), { text, copied: '', given: true })
  return !problem
}

/** Press keys on the Screen: ['Control', 'v'] is Ctrl+V. */
function press(screen, keys) {
  const send = (type, key, code) =>
    picture(screen)?.dispatchEvent(new KeyboardEvent(type, { key, code, cancelable: true, ...locks }))
  const modifiers = keys.slice(0, -1)
  const key = keys.at(-1)
  const code = key.length === 1 ? `Key${key.toUpperCase()}` : key
  if (MAC) ['MetaLeft', 'MetaRight'].forEach(side => send('keyup', 'Meta', side)) // the viewer holds it down, as Alt
  modifiers.forEach(name => send('keydown', name, `${name}Left`))
  send('keydown', key, code)
  send('keyup', key, code)
  modifiers.filter(name => !held.has(`${name}Left`)).forEach(name => send('keyup', name, `${name}Left`))
}

async function fromButton(screen) {
  let text = ''
  try {
    text = await navigator.clipboard.readText()
  } catch {
    // You or the browser said no. Then there is still the box
  }
  if (!text) return box(screen)
  if (give(screen, text)) press(screen, EVERYWHERE)
  picture(screen)?.focus()
}

/** A field over the Screen to paste or type into. */
function box(screen) {
  screen.parentElement.querySelector('[data-paste]')?.remove()
  const form = document.createElement('form')
  form.dataset.paste = 'box'
  form.style.cssText = 'position:absolute;inset:8px 8px auto;z-index:1;display:flex;flex-wrap:wrap;gap:8px;padding:8px;' +
    'border:1px solid #666;border-radius:8px;background:#1c1e22;color:#eee;font-size:16px' // smaller, and iPhones zoom in
  form.innerHTML = '<textarea rows="3" placeholder="Paste or type the text here" aria-label="Text for the Screen" ' +
    'enterkeyhint="send" autocapitalize="off" autocorrect="off" autocomplete="off" spellcheck="false" ' + // passwords
    'style="flex:1 1 100%;padding:6px;border-radius:4px;background:#000;color:inherit"></textarea>' +
    '<button style="padding:4px 14px;border-radius:4px;background:#2f6fed;color:#fff">Send</button>' +
    '<button type="button" style="padding:4px 14px">Cancel</button>'
  const [field, , cancel] = form.children
  const close = () => {
    form.remove()
    picture(screen)?.focus()
  }
  form.onsubmit = event => {
    event.preventDefault()
    if (!field.value || give(screen, field.value)) {
      if (field.value) press(screen, EVERYWHERE)
      close()
    }
  }
  field.onkeydown = event => {
    if (event.key === 'Escape') close()
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return
    event.preventDefault()
    form.requestSubmit()
  }
  cancel.onclick = close
  screen.parentElement.append(form)
  field.focus()
}

/** What you pasted, maybe a password, must not stay on the Screen for the bot. The viewer's Reconnect button clears it. */
function clear(canvas) {
  if (notes.get(canvas).given) {
    canvas?.closest('[data-slot="bot-screen-pane"]')?.querySelector('.codicon-refresh')?.closest('button')?.click()
  }
  notes.delete(canvas)
}

/** Our buttons beside "Hand back", on every Screen that you control. */
function buttons() {
  for (const canvas of notes.keys()) if (!canvas?.closest(SCREEN)) clear(canvas) // handed back
  for (const header of document.querySelectorAll('[data-slot="bot-screen-header"]')) {
    header.style.flexWrap = 'wrap' // on a phone, also Hermes's own buttons don't fit otherwise
    const pane = header.parentElement
    const screen = pane.querySelector(SCREEN)
    if (!screen) pane.querySelectorAll('[data-paste]').forEach(ours => ours.remove())
    else if (!header.querySelector('[data-paste]')) {
      const add = (name, icon, title, onclick) => {
        const button = Object.assign(document.createElement('button'), { type: 'button', title, onclick })
        button.dataset.paste = name
        button.className = header.querySelector('button')?.className ?? '' // looks like "Hand back"
        button.innerHTML = `<i aria-hidden="true" class="codicon codicon-${icon}"></i> ${name}`
        header.append(button)
      }
      add('Paste', 'clippy', `Paste into the Screen (${MAC ? '⌘V' : 'Ctrl+V'})`, () => fromButton(screen))
      // The Screen doesn't open the keyboard of a phone
      if (matchMedia('(pointer: coarse)').matches) add('Type', 'edit', 'Type into the Screen', () => box(screen))
    }
  }
}

export default {
  id: 'paste-into-screen',
  name: 'Paste into the Screen',
  description: "Ctrl+V (Mac: ⌘V) and a Paste button for a bot's live Screen, while you control it.",
  register(ctx) {
    for (const type of ['keydown', 'keyup']) ctx.addEventListener(window, type, onKey, true)
    ctx.addEventListener(window, 'paste', onPaste, true)
    ctx.addEventListener(window, 'blur', () => { // you may copy something elsewhere
      notes.forEach(note => { note.copied = '' })
      held.clear()
    }, true)
    ctx.setInterval(buttons, 500)
    ctx.onDispose(() => {
      for (const canvas of notes.keys()) clear(canvas)
      document.querySelectorAll('[data-paste]').forEach(ours => ours.remove())
    })
  }
}
