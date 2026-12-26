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
const describeShortage = require('./shortage')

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
    require('./window-fix')(bot._client)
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
      .map(e => {
        const item = e.name === 'item' ? e.getDroppedItem() : null
        return {
          type: e.name,
          distance: e.position.distanceTo(from),
          position: [e.position.x, e.position.y, e.position.z],
          ...(item && { item: item.name, count: item.count })
        }
      })
      .sort((a, b) => a.distance - b.distance)
  }
}

const AROUND = [[0, -1, 0], [1, 0, 0], [-1, 0, 0], [0, 0, 1], [0, 0, -1], [0, 1, 0]]

// Nearest blocks of one type, or of a family: "log" also finds "oak_log".
// Blocks with no open side are left out: a player could not know of them.
function findBlocks ({ block: wanted, radius, count }) {
  requireBot()
  const ids = Object.values(bot.registry.blocksByName)
    .filter(({ name }) => (name === wanted || name.endsWith(`_${wanted}`)) && !name.startsWith('stripped_'))
    .map(({ id }) => id)
  const open = block => AROUND.some(([dx, dy, dz]) => {
    const beside = bot.blockAt(block.position.offset(dx, dy, dz))
    return beside && (beside.transparent || beside.boundingBox === 'empty')
  })
  return {
    known: ids.length > 0,
    blocks: bot.findBlocks({ matching: ids, useExtraInfo: open, maxDistance: radius, count })
      .map(p => ({ type: bot.blockAt(p).name, position: [p.x, p.y, p.z] }))
  }
}

// ── Operations: at most one runs at a time ────────────────────────────────

// Whether a bot with its feet at `feet` stands next to a block and can work on it.
// Leaves may be in the way: they break in a moment, and dig names the first one.
function canWorkFrom (feet, block, margin = 0) {
  const middle = block.offset(0.5, 0.5, 0.5)
  if (Math.hypot(feet.x - middle.x, feet.z - middle.z) > 3 - margin) return false
  const from = feet.offset(0, 1.62, 0)
  if (from.distanceTo(middle) > PLACE_REACH - margin) return false
  const solid = (candidate, ray) => !candidate.name.endsWith('_leaves') &&
    ray.intersect(candidate.shapes, candidate.position)
  const hit = bot.world.raycast(from, middle.minus(from).normalize(), PLACE_REACH + 1, solid)
  // Leaves are never a hit, so when a leaf itself is the target nothing is one.
  return hit ? hit.position.equals(block) : bot.blockAt(block)?.name.endsWith('_leaves') === true
}

// A player collects a drop within one block of their sides, so a drop in a gap too
// low to enter can still be picked up from beside it.
const collects = (feet, drop, reach = 1.2) => Math.abs(feet.x - drop.x) <= reach && Math.abs(feet.z - drop.z) <= reach &&
  drop.y - feet.y > -0.4 && drop.y - feet.y < 2

function droppedAt (x, y, z) {
  const middle = new lib.Vec3(Math.floor(x) + 0.5, Math.floor(y) + 0.5, Math.floor(z) + 0.5)
  return Object.values(bot.entities)
    .find(e => e.name === 'item' && e.position.distanceTo(middle) <= 0.9)?.position.clone()
}

function goalFor (x, y, z) {
  const { Goal, GoalBlock, GoalXZ } = lib.goals
  if (y === null || y === undefined) return { goal: new GoalXZ(x, z) }
  const block = bot.blockAt(new lib.Vec3(x, y, z))
  const drop = droppedAt(x, y, z)
  if (drop) {
    const goal = new Goal()
    goal.heuristic = node => Math.hypot(node.x + 0.5 - drop.x, node.z + 0.5 - drop.z) + Math.abs(node.y - drop.y)
    goal.isEnd = node => collects(new lib.Vec3(node.x + 0.5, node.y, node.z + 0.5), drop, 0.9)
    return { goal, drop }
  }
  // Nobody can stand inside a full block. Walk up to it instead, as a player
  // does with a tree.
  if (block?.boundingBox !== 'block' || !block.shapes.some(shape => shape[4] >= 1)) {
    return { goal: new GoalBlock(x, y, z) }
  }
  const goal = new Goal()
  goal.heuristic = node => Math.hypot(node.x - block.position.x, node.z - block.position.z) +
    Math.abs(node.y - block.position.y)
  // The bot stops up to half a block short of the last node.
  goal.isEnd = node => canWorkFrom(new lib.Vec3(node.x + 0.5, node.y, node.z + 0.5), block.position, 0.5)
  return { goal, beside: block }
}

async function goto (_operation, { x, y, z }) {
  const { goal, beside, drop } = goalFor(x, y, z)
  const before = corrections
  const had = carried()
  let failure = null
  try {
    await bot.pathfinder.goto(goal)
  } catch (error) {
    failure = error
  }
  if (_operation.reason) throw failure ?? new Error('stopped')
  halt()
  // Items reach the inventory a few ticks after the bot touches them.
  await bot.waitForTicks(drop ? 10 : 4)
  // goto() also resolves when no step towards the goal exists, so arrival is
  // decided by where the bot stands.
  const p = bot.entity.position
  const arrived = beside
    ? canWorkFrom(p, beside.position)
    : (drop && collects(p, drop)) || Math.floor(p.x) === Math.floor(x) && Math.floor(p.z) === Math.floor(z) &&
      (y === null || y === undefined || Math.abs(p.y - Math.floor(y)) <= 1)
  if (!arrived) throw new Refusal('NOT_REACHABLE', failure?.message ?? 'no walkable path to the target')
  return { position: [p.x, p.y, p.z], corrections: corrections - before, beside: beside?.name ?? null, collected: gained(had) }
}

function loadedBlock ({ x, y, z }) {
  const block = bot.blockAt(new lib.Vec3(x, y, z))
  if (!block) throw new Refusal('NOT_LOADED', 'the target block is not loaded')
  return block
}

function carried () {
  const counts = {}
  for (const { name, count } of bot.inventory.items()) counts[name] = (counts[name] ?? 0) + count
  return counts
}

const gained = before => Object.entries(carried())
  .map(([item, count]) => ({ item, count: count - (before[item] ?? 0) }))
  .filter(({ count }) => count > 0)

async function dig (_operation, target) {
  const block = loadedBlock(target)
  if (['air', 'cave_air', 'void_air'].includes(block.name)) throw new Refusal('NO_BLOCK', 'there is no block at the target')
  if (!block.diggable) throw new Refusal('UNBREAKABLE', `${block.name} cannot be broken`)
  if (!bot.canDigBlock(block)) throw new Refusal('NOT_REACHABLE', `${block.name} is out of reach`)
  const tool = bot.pathfinder.bestHarvestTool(block)
  const before = carried()
  if (tool) await bot.equip(tool, 'hand')
  if (_operation.reason) throw new Error('stopped')
  try {
    await bot.dig(block, true, 'raycast')
  } catch (error) {
    if (error.message === 'Block not in view') {
      const middle = block.position.offset(0.5, 0.5, 0.5)
      const front = bot.world.raycast(eye(), middle.minus(eye()).normalize(), PLACE_REACH + 1)
      const where = front ? `${front.name} at (${front.position.x}, ${front.position.y}, ${front.position.z})` : 'another block'
      throw new Refusal('NOT_VISIBLE', `${block.name} is behind ${where}; break that first or look from elsewhere`)
    }
    throw error
  }
  // The client predicts the break; a server that refuses it sends the block back.
  await sleep(300)
  if (bot.blockAt(block.position)?.type === block.type) throw new Refusal('REFUSED', `the server kept the ${block.name}`)
  // Drops can be picked up half a second after they appear. Report what is still
  // lying there once a bot standing close enough would have collected it.
  await sleep(700)
  const middle = block.position.offset(0.5, 0.5, 0.5)
  const drops = Object.values(bot.entities)
    .filter(e => e.name === 'item' && e.position.distanceTo(middle) <= 6)
    .map(e => ({ item: e.getDroppedItem()?.name ?? null, position: [e.position.x, e.position.y, e.position.z] }))
  return { block: block.name, tool: tool?.name ?? null, drops, collected: gained(before) }
}

// A neighbour whose face towards the target the bot can see and click.
function placementReference (target) {
  const from = eye()
  for (const [dx, dy, dz] of AROUND) {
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

// Whether a block here would overlap the bot itself.
function standsIn (x, y, z) {
  const p = bot.entity.position
  return p.x + 0.3 > x && p.x - 0.3 < x + 1 && p.z + 0.3 > z && p.z - 0.3 < z + 1 && p.y + 1.8 > y && p.y < y + 1
}

// The nearest spot on the ground beside the bot that can take a block.
function freeSpot () {
  const feet = bot.entity.position.floored()
  const spots = []
  for (let dx = -3; dx <= 3; dx++) {
    for (let dz = -3; dz <= 3; dz++) {
      for (let dy = -1; dy <= 1; dy++) spots.push(feet.offset(dx, dy, dz))
    }
  }
  return spots
    .filter(spot => bot.blockAt(spot)?.name.endsWith('air') && !standsIn(spot.x, spot.y, spot.z) &&
      bot.blockAt(spot.offset(0, -1, 0))?.boundingBox === 'block' && placementReference(spot))
    .sort((a, b) => a.distanceTo(feet) - b.distanceTo(feet))[0]
}

async function place (_operation, { x, y, z, item: name }) {
  if (x === null) {
    const spot = freeSpot()
    if (!spot) throw new Refusal('NOT_REACHABLE', 'no free spot on the ground nearby; walk somewhere more open')
    ;({ x, y, z } = spot)
  }
  if (standsIn(x, y, z)) throw new Refusal('OCCUPIED', 'the bot is standing there; choose a spot beside it')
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
  return { block: placed.name, position: [x, y, z] }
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

async function equip (_operation, { item: name }) {
  const item = bot.inventory.items().find(candidate => candidate.name === name)
  if (!item) throw new Refusal('NO_ITEM', `no ${name} in the inventory`)
  await bot.equip(item, 'hand')
  return { item: bot.heldItem?.name ?? null }
}

function reachableTable () {
  const from = eye()
  return bot.findBlock({
    matching: bot.registry.blocksByName.crafting_table.id,
    maxDistance: PLACE_REACH + 1,
    useExtraInfo: block => {
      const middle = block.position.offset(0.5, 0.5, 0.5)
      if (from.distanceTo(middle) > PLACE_REACH) return false
      const hit = bot.world.raycast(from, middle.minus(from).normalize(), PLACE_REACH + 1)
      return hit?.position.equals(block.position)
    }
  })
}

async function craft (_operation, { item: name, amount }) {
  const wanted = bot.registry.itemsByName[name]
  if (!wanted) throw new Refusal('UNKNOWN_ITEM', `there is no item called ${name}`)
  const variants = bot.recipesAll(wanted.id, null, true)
  if (variants.length === 0) throw new Refusal('NO_RECIPE', `${name} has no crafting recipe`)
  const have = id => bot.inventory.count(id, null)
  const before = have(wanted.id)
  const crafted = () => have(wanted.id) - before
  const missing = recipe => recipe.delta
    .filter(({ id, count }) => id !== wanted.id && have(id) + count < 0)
    .map(({ id, count }) => ({ name: bot.registry.items[id].name, count: -count - have(id) }))
  let usedTable = false
  while (crafted() < amount) {
    // One craft at a time, so a stop never leaves items in the grid.
    if (_operation.reason) throw new Error('stopped')
    const recipe = variants.find(variant => missing(variant).length === 0)
    if (!recipe) {
      throw new Refusal('NO_INGREDIENTS', `made ${crafted()} ${name}; still need ${describeShortage(variants.map(missing))}`)
    }
    const table = recipe.requiresTable ? reachableTable() : null
    if (recipe.requiresTable && !table) {
      throw new Refusal('NEEDS_TABLE', `${name} needs a visible crafting_table within reach`)
    }
    usedTable ||= table !== null
    const count = crafted()
    await bot.craft(recipe, 1, table)
    // Mineflayer predicts the result; this asks the server for the real one. An
    // earlier inventory update can arrive just before the answer, so let it settle.
    await bot._syncWindow(bot.inventory)
    await bot.waitForTicks(5)
    if (crafted() <= count) throw new Refusal('REFUSED', `the server did not craft ${name}`)
  }
  return { item: name, count: crafted(), table: usedTable }
}

const OPERATIONS = { goto, dig, place, attack, consume, equip, craft }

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
  find_blocks: findBlocks,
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
