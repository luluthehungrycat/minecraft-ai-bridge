'use strict'
// mineflayer-pathfinder 2.4.5 moves the nodes of a found path to block centres
// in place. A search longer than one tick hands out partial paths made of nodes
// it is still using, so its goal node stops matching the goal and a reachable
// target ends in "No path to the goal!". Giving out copies keeps them apart.
// Remove once an upstream release no longer needs it (index.test.js covers it).
const AStar = require('mineflayer-pathfinder/lib/astar')

const makeResult = AStar.prototype.makeResult
AStar.prototype.makeResult = function (status, node) {
  const result = makeResult.call(this, status, node)
  result.path = result.path.map(move => Object.assign(Object.create(Object.getPrototypeOf(move)), move))
  return result
}
