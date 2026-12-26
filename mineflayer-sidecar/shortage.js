'use strict'
// Says what the recipes closest to completion lack. `shortages` holds, for each
// recipe variant, the missing [{name, count}]. Equally close variants that differ
// only by kind become "2 planks (any one kind)": naming one arbitrary kind sent an
// LLM looking for cherry trees.
module.exports = function describeShortage (shortages) {
  const total = shortage => shortage.reduce((sum, { count }) => sum + count, 0)
  const least = Math.min(...shortages.map(total))
  const closest = shortages.filter(shortage => total(shortage) === least)
  const family = name => name.split('_').pop()
  const kinds = new Map()
  for (const { name } of closest.flat()) {
    kinds.set(family(name), (kinds.get(family(name)) ?? new Set()).add(name))
  }
  const describe = ({ name, count }) => kinds.get(family(name)).size > 1
    ? `${count} ${family(name)} (any one kind)`
    : `${count} ${name}`
  return [...new Set(closest.map(shortage => shortage.map(describe).join(' and ')))].join(', or ')
}
