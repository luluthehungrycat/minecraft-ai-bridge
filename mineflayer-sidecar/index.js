'use strict'
// Mineflayer game client for minecraft-ai-bridge, driven over stdio.
//
// Newline-delimited JSON. Requests: {id, method, params}. Replies: {id, result}
// or {id, error: {code, message}}. Notifications: {event, ...}. stdout carries
// only this protocol; logs go to stderr. One process is one server connection:
// it exits when the connection or stdin ends, and the bridge starts another.
//
// Authorization, reach limits and idempotency live in the bridge. This process
// only does what a survival player could do, and never sends a command.

const readline = require('readline')

console.log = console.info = console.debug = console.error

const PROTOCOL = 1
const WATCHDOG_MS = 5000
const PLACE_REACH = 4.5
const ATTACK_REACH = 3
// A walk must not enter these (pathfinder already avoids fire, cobweb and lava).
const HAZARDS = ['soul_fire', 'campfire', 'soul_campfire', 'sweet_berry_bush', 'powder_snow',
  'wither_rose', 'nether_portal', 'end_portal']

let bot = null
let lib = null
let ready = false
let current = null // the one running operation: {id, reason, cancel}
let lastInput = Date.now()
let attacker = null
let deathMessage = null
let corrections = 0

class Refusal extends Error {
  constructor (code, message) {
    super(message)
    this.code = code
  }
}

const send = (message, done) => process.stdout.write(JSON.stringify(message) + '\n', done)
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const eye = () => bot.entity.position.offset(0, bot.entity.eyeHeight, 0)

function halt () {
  if (!bot || !ready) return
  // pathfinder.stop() would walk on to a safe node; dropping the goal does not.
  bot.pathfinder.setGoal(null)
  bot.clearControlStates()
  bot.stopDigging?.()
}

function abort (operation, reason) {
  if (!operation || operation.reason) return
  operation.reason = reason
  halt()
  operation.cancel?.()
}

function requireBot () {
  if (!ready) throw new Refusal('NOT_CONNECTED', 'the bot is not in the world')
}

// ── Connection ────────────────────────────────────────────────────────────

function connect ({ host, port, username, version }) {
  if (bot) throw new Refusal('BUSY', 'already connected')
  require('./pathfinder-fix')
  lib = {
    mineflayer: require('mineflayer'),
    ...require('mineflayer-pathfinder'),
    Vec3: require('vec3').Vec3
  }
  return new Promise((resolve, reject) => {
    bot = lib.mineflayer.createBot({ host, port, username, version, auth: 'offline', hideErrors: true })
    bot.loadPlugin(lib.pathfinder)
    bot.on('error', error => console.error('client error:', error.message))
    let kicked = null
    bot.on('kicked', reason => { kicked = JSON.stringify(reason) })
    bot.once('end', cause => {
      const reason = kicked ? `kicked: ${kicked}` : cause
      reject(new Refusal('NOT_CONNECTED', `connection ended: ${reason}`))
      // Running operations get no reply: the bridge must treat them as unknown.
      send({ event: 'end', reason: String(reason) }, () => process.exit(0))
    })
    bot.once('spawn', () => prepare().then(resolve, reject))
  })
}

async function prepare () {
  await bot.waitForChunksToLoad()
  // Minecraft sizes are floats; the library's 0.3 half width puts the bot
  // 1.2e-8 inside a wall it touches and the server rejects the move
  // (prismarine-physics#159).
  bot.physics.playerHalfWidth = Math.fround(0.6) / 2
  bot.physics.playerHeight = Math.fround(1.8)
  // Permission to walk is not permission to change the world.
  const movements = new lib.Movements(bot)
  movements.canDig = false
  movements.canOpenDoors = false
  movements.allow1by1towers = false
  movements.scafoldingBlocks = []
  movements.allowParkour = false
  movements.maxDropDown = 3
  movements.infiniteLiquidDropdownDistance = false
  for (const name of HAZARDS) {
    const block = bot.registry.blocksByName[name]
    if (block) movements.blocksToAvoid.add(block.id)
  }
  bot.pathfinder.setMovements(movements)

  bot.on('forcedMove', () => { corrections++ })
  bot.on('entityHurt', (entity, source) => {
    if (entity !== bot.entity) return
    attacker = source && source !== bot.entity
      ? { type: source.name ?? null, uuid: source.uuid ?? null, at: Date.now() }
      : null
  })
  const ChatMessage = require('prismarine-chat')(bot.registry)
  bot._client.on('death_combat_event', packet => {
    try { deathMessage = ChatMessage.fromNotch(packet.message).toString() } catch { deathMessage = null }
  })
  bot.on('death', () => {
    abort(current, 'DIED')
    // The message packet can arrive just after the health update.
    setTimeout(() => {
      send({ event: 'died', message: deathMessage || `${bot.username} died` })
      deathMessage = null
    }, 100)
  })
  ready = true
  return { username: bot.username, version: bot.version }
}

// ── Reads ─────────────────────────────────────────────────────────────────

// Window slot to the slot number /data shows for a player's Inventory.
function inventorySlot (slot) {
  if (slot >= 36 && slot <= 44) return slot - 36
  if (slot >= 9 && slot <= 35) return slot
  return null // armour, off hand, crafting grid
}

function observe () {
  requireBot()
  const p = bot.entity.position
  return {
    position: [p.x, p.y, p.z],
    on_ground: bot.entity.onGround,
    health: bot.health ?? null,
    food: bot.food ?? null,
    time: bot.time.timeOfDay ?? null,
    raining: bot.isRaining,
    thundering: bot.thunderState > 0,
    dimension: bot.game.dimension ?? null,
    game_mode: bot.game.gameMode ?? null,
    players: Object.keys(bot.players),
    held_slot: bot.quickBarSlot,
    inventory: bot.inventory.items()
      .filter(item => inventorySlot(item.slot) !== null)
      .map(item => ({
        id: `minecraft:${item.name}`,
        count: item.count,
        slot: inventorySlot(item.slot),
        damage: item.durabilityUsed || 0
      })),
    attacker: attacker && {
      type: attacker.type, uuid: attacker.uuid, age_ticks: Math.floor((Date.now() - attacker.at) / 50)
    }
  }
}

function blockAt ({ x, y, z }) {
  requireBot()
  const block = bot.blockAt(new lib.Vec3(x, y, z))
  return { block: block && block.name, biome: block?.biome?.name || null }
}

function entities ({ radius }) {
  requireBot()
  const from = bot.entity.position
  return {
    entities: Object.values(bot.entities)
      .filter(e => e !== bot.entity && e.name && e.position.distanceTo(from) <= radius)
      .map(e => ({ type: e.name, distance: e.position.distanceTo(from) }))
      .sort((a, b) => a.distance - b.distance)
  }
}

// ── Operations: at most one runs at a time ────────────────────────────────

async function goto (_operation, { x, y, z }) {
  const { GoalBlock, GoalXZ } = lib.goals
  const goal = y === null || y === undefined ? new GoalXZ(x, z) : new GoalBlock(x, y, z)
  const before = corrections
  let failure = null
  try {
    await bot.pathfinder.goto(goal)
  } catch (error) {
    failure = error
  }
  if (_operation.reason) throw failure ?? new Error('stopped')
  halt()
  await bot.waitForTicks(4)
  // goto() also resolves when no step towards the goal exists, so arrival is
  // decided by where the bot stands.
  const p = bot.entity.position
  const arrived = Math.floor(p.x) === Math.floor(x) && Math.floor(p.z) === Math.floor(z) &&
    (y === null || y === undefined || Math.abs(p.y - Math.floor(y)) <= 1)
  if (!arrived) throw new Refusal('NOT_REACHABLE', failure?.message ?? 'no walkable path to the target')
  return { position: [p.x, p.y, p.z], corrections: corrections - before }
}

function loadedBlock ({ x, y, z }) {
  const block = bot.blockAt(new lib.Vec3(x, y, z))
  if (!block) throw new Refusal('NOT_LOADED', 'the target block is not loaded')
  return block
}

async function dig (_operation, target) {
  const block = loadedBlock(target)
  if (['air', 'cave_air', 'void_air'].includes(block.name)) throw new Refusal('NO_BLOCK', 'there is no block at the target')
  if (!block.diggable) throw new Refusal('UNBREAKABLE', `${block.name} cannot be broken`)
  if (!bot.canDigBlock(block)) throw new Refusal('NOT_REACHABLE', `${block.name} is out of reach`)
  const tool = bot.pathfinder.bestHarvestTool(block)
  if (tool) await bot.equip(tool, 'hand')
  if (_operation.reason) throw new Error('stopped')
  try {
    await bot.dig(block, true, 'raycast')
  } catch (error) {
    if (error.message === 'Block not in view') throw new Refusal('NOT_VISIBLE', `${block.name} is behind another block`)
    throw error
  }
  // The client predicts the break; a server that refuses it sends the block back.
  await sleep(300)
  if (bot.blockAt(block.position)?.type === block.type) throw new Refusal('REFUSED', `the server kept the ${block.name}`)
  return { block: block.name, tool: tool?.name ?? null }
}

// A neighbour whose face towards the target the bot can see and click.
function placementReference (target) {
  const from = eye()
  for (const [dx, dy, dz] of [[0, -1, 0], [1, 0, 0], [-1, 0, 0], [0, 0, 1], [0, 0, -1], [0, 1, 0]]) {
    const reference = bot.blockAt(target.offset(dx, dy, dz))
    if (!reference || reference.boundingBox !== 'block') continue
    const point = target.offset(0.5 + dx / 2, 0.5 + dy / 2, 0.5 + dz / 2)
    if (from.distanceTo(point) > PLACE_REACH) continue
    const hit = bot.world.raycast(from, point.minus(from).normalize(), PLACE_REACH + 1)
    if (!hit || !hit.position.equals(reference.position) || hit.intersect.distanceTo(point) > 0.1) continue
    return { reference, face: new lib.Vec3(-dx, -dy, -dz) }
  }
  return null
}

async function place (_operation, { x, y, z, item: name }) {
  const occupied = loadedBlock({ x, y, z })
  if (occupied.boundingBox !== 'empty') throw new Refusal('OCCUPIED', `${occupied.name} is already there`)
  const item = bot.inventory.items().find(candidate => candidate.name === name)
  if (!item) throw new Refusal('NO_ITEM', `no ${name} in the inventory`)
  if (!bot.registry.blocksByName[name]) throw new Refusal('NOT_A_BLOCK', `${name} is not placed as a block`)
  const found = placementReference(new lib.Vec3(x, y, z))
  if (!found) throw new Refusal('NOT_REACHABLE', 'no visible block face within reach to place against')
  await bot.equip(item, 'hand')
  if (_operation.reason) throw new Error('stopped')
  // Sneaking places against a chest or door instead of opening it.
  bot.setControlState('sneak', true)
  await bot.waitForTicks(2)
  if (_operation.reason) throw new Error('stopped')
  try {
    await bot._placeBlockWithOptions(found.reference, found.face, { swingArm: 'right', forceLook: true })
  } catch (error) {
    // Decided below by what the server says is there now.
    console.error('place:', error.message)
  } finally {
    bot.setControlState('sneak', false)
  }
  const placed = bot.blockAt(new lib.Vec3(x, y, z))
  if (!placed || placed.type === occupied.type) throw new Refusal('REFUSED', `the server did not place ${name}`)
  return { block: placed.name }
}

function distanceToHitbox (from, entity) {
  const half = (entity.width ?? 0.6) / 2
  const clamp = (v, low, high) => Math.min(Math.max(v, low), high)
  const p = entity.position
  return from.distanceTo(new lib.Vec3(
    clamp(from.x, p.x - half, p.x + half),
    clamp(from.y, p.y, p.y + (entity.height ?? 1.8)),
    clamp(from.z, p.z - half, p.z + half)))
}

async function attack (_operation, { types }) {
  const from = eye()
  const target = Object.values(bot.entities)
    .filter(e => e !== bot.entity && types.includes(e.name))
    .map(entity => ({ entity, distance: distanceToHitbox(from, entity) }))
    .filter(({ entity, distance }) => {
      if (distance > ATTACK_REACH) return false
      const aim = entity.position.offset(0, (entity.height ?? 1.8) * 0.8, 0)
      const wall = bot.world.raycast(from, aim.minus(from).normalize(), from.distanceTo(aim))
      return !wall
    })
    .sort((a, b) => a.distance - b.distance)[0]?.entity
  if (!target) throw new Refusal('NO_TARGET', 'no matching mob within reach')
  await bot.lookAt(target.position.offset(0, (target.height ?? 1.8) * 0.8, 0), true)
  const hurt = new Promise(resolve => {
    const done = hit => {
      bot.removeListener('entityHurt', onHurt)
      clearTimeout(timer)
      resolve(hit)
    }
    const onHurt = entity => { if (entity === target) done(true) }
    const timer = setTimeout(() => done(false), 1000)
    bot.on('entityHurt', onHurt)
  })
  bot.attack(target)
  return { type: target.name, hit: await hurt }
}

async function consume (_operation, { item: name }) {
  const item = bot.inventory.items().find(candidate => candidate.name === name)
  if (!item) throw new Refusal('NO_ITEM', `no ${name} in the inventory`)
  await bot.equip(item, 'hand')
  if (_operation.reason) throw new Error('stopped')
  _operation.cancel = () => bot.deactivateItem()
  try {
    await bot.consume()
  } catch (error) {
    if (error.message === 'Food is full') throw new Refusal('NOT_HUNGRY', 'the food bar is full')
    throw error
  }
  return { health: bot.health, food: bot.food }
}

const OPERATIONS = { goto, dig, place, attack, consume }

async function operate (id, method, params) {
  requireBot()
  if (current) throw new Refusal('BUSY', 'another operation is running')
  if (!bot.isAlive) throw new Refusal('DIED', 'the bot is dead')
  const operation = { id, reason: null, cancel: null }
  current = operation
  const timer = setTimeout(() => abort(operation, 'TIMEOUT'), params.deadline_ms)
  try {
    return await OPERATIONS[method](operation, params)
  } catch (error) {
    if (operation.reason) throw new Refusal(operation.reason, `${method} ended early`)
    throw error
  } finally {
    clearTimeout(timer)
    halt()
    current = null
  }
}

// ── Protocol ──────────────────────────────────────────────────────────────

const METHODS = {
  ping: () => ({}),
  connect,
  observe,
  block_at: blockAt,
  entities,
  chat ({ message }) {
    requireBot()
    // The library sends a line starting with "/" as a command, and splits
    // messages into lines.
    if (typeof message !== 'string' || message.split(/[\r\n]/).some(line => line.trimStart().startsWith('/'))) {
      throw new Refusal('NOT_ALLOWED', 'chat cannot run commands')
    }
    bot.chat(message)
    return {}
  },
  stop ({ operation }) {
    // Names its operation, so a late stop never ends the next one.
    const matches = current !== null && current.id === operation
    if (matches) abort(current, 'INTERRUPTED')
    return { stopped: matches }
  }
}

async function handle (line) {
  lastInput = Date.now()
  let request
  try {
    request = JSON.parse(line)
  } catch {
    console.error('ignored a line that is not JSON')
    return
  }
  const { id, method, params = {} } = request
  try {
    let result
    if (Object.hasOwn(OPERATIONS, method)) result = await operate(id, method, params)
    else if (Object.hasOwn(METHODS, method)) result = await METHODS[method](params)
    else throw new Refusal('UNKNOWN_METHOD', `unknown method ${method}`)
    send({ id, result })
  } catch (error) {
    if (!error.code) console.error(error)
    send({ id, error: { code: error instanceof Refusal ? error.code : 'FAILED', message: error.message } })
  }
}

function quit () {
  halt()
  try { bot?.quit() } catch {}
  setTimeout(() => process.exit(0), 200)
}

setInterval(() => {
  // The bridge pings every second. If it hangs, stop acting for it.
  if (current && Date.now() - lastInput > WATCHDOG_MS) abort(current, 'WATCHDOG')
}, 500).unref()

process.stdout.on('error', () => process.exit(1))
process.on('uncaughtException', error => {
  console.error(error)
  process.exit(1)
})
readline.createInterface({ input: process.stdin }).on('line', handle).on('close', quit)
send({ event: 'hello', protocol: PROTOCOL })
