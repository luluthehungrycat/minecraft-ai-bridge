'use strict'
// Protocol checks that need no Minecraft server.
const { test } = require('node:test')
const assert = require('node:assert')
const { spawn } = require('node:child_process')
const net = require('node:net')
const path = require('node:path')
const readline = require('node:readline')

function start () {
  const child = spawn(process.execPath, [path.join(__dirname, 'index.js')], { stdio: ['pipe', 'pipe', 'ignore'] })
  const lines = readline.createInterface({ input: child.stdout })[Symbol.asyncIterator]()
  return {
    child,
    next: async () => JSON.parse((await lines.next()).value),
    send: message => child.stdin.write(JSON.stringify(message) + '\n'),
    exited: new Promise(resolve => child.on('exit', resolve))
  }
}

test('greets, answers, refuses to act before it has joined, and ends with stdin', async () => {
  const side = start()
  assert.deepStrictEqual(await side.next(), { event: 'hello', protocol: 1 })
  side.child.stdin.write('not json\n')
  side.send({ id: 1, method: 'ping' })
  assert.deepStrictEqual(await side.next(), { id: 1, result: {} })
  for (const method of ['observe', 'goto', 'dig', 'place', 'attack', 'consume', 'chat']) {
    side.send({ id: 2, method, params: { deadline_ms: 100 } })
    assert.strictEqual((await side.next()).error.code, 'NOT_CONNECTED', method)
  }
  side.send({ id: 3, method: 'constructor' })
  assert.strictEqual((await side.next()).error.code, 'UNKNOWN_METHOD')
  side.send({ id: 4, method: 'stop', params: { operation: 9 } })
  assert.deepStrictEqual(await side.next(), { id: 4, result: { stopped: false } })
  side.child.stdin.end()
  assert.strictEqual(await side.exited, 0)
})

test('a failed login ends the process', async () => {
  const server = net.createServer().listen(0, '127.0.0.1')
  await new Promise(resolve => server.on('listening', resolve))
  const { port } = server.address()
  await new Promise(resolve => server.close(resolve))
  const side = start()
  await side.next()
  side.send({ id: 1, method: 'connect', params: { host: '127.0.0.1', port, username: 'Steve', version: '26.1' } })
  await side.exited
})

test('a search split over ticks survives changes to the paths it hands out', () => {
  require('./pathfinder-fix')
  const AStar = require('mineflayer-pathfinder/lib/astar')
  const Move = require('mineflayer-pathfinder/lib/move')
  const { GoalXZ } = require('mineflayer-pathfinder').goals
  const movements = {
    getNeighbors: ({ x, z }) => [[1, 0], [-1, 0], [0, 1], [0, -1]]
      .map(([dx, dz]) => new Move(x + dx, 0, z + dz, 0, 1))
      .filter(move => Math.abs(move.x) < 9 && Math.abs(move.z) < 9)
  }
  // A tick limit below zero ends every tick before it expands a node, so let
  // one node through at a time.
  const search = new AStar(new Move(0, 0, 0, 0, 0), movements, new GoalXZ(5, 5), 5000)
  let result
  do {
    let budget = 1
    search.openHeap.isEmpty = function () {
      if (budget-- <= 0) search.tickTimeout = -1
      return this.heap.length === 1
    }
    search.tickTimeout = 1000
    result = search.compute()
    // What postProcessPath does to every path, partial ones included.
    for (const move of result.path) { move.x += 0.5; move.z += 0.5 }
  } while (result.status === 'partial')
  assert.strictEqual(result.status, 'success')
})
