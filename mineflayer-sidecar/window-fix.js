'use strict'
// Every window has its own state ID, but mineflayer 4.39.1 sends the last one it
// saw for any window. While a crafting table is open the server also updates the
// inventory, so clicks carried the wrong ID. The server then answered each with
// its older contents, which overwrote the client's model halfway through a craft.
module.exports = function fixWindowState (client) {
  const states = new Map()
  const remember = ({ windowId, stateId }) => { states.set(windowId, stateId) }
  client.on('window_items', remember)
  client.on('set_slot', remember)
  const write = client.write
  client.write = function (name, packet) {
    // -1 is deliberate: it asks the server for the full contents.
    if (name === 'window_click' && packet.stateId !== -1 && states.has(packet.windowId)) {
      packet = { ...packet, stateId: states.get(packet.windowId) }
    }
    return write.call(this, name, packet)
  }
}
