import { ItemStack, system, world } from "@minecraft/server";

let storage, phase = 0;
const item = value => value ? [value.typeId, value.amount] : null;
function report(event, details = {}) {
  console.warn("EP37 " + JSON.stringify({ event, ...details }));
}

world.afterEvents.playerSpawn.subscribe(({ initialSpawn, player }) => {
  if (!initialSpawn || storage) return;
  system.runTimeout(() => {
    storage = world.virtualContainerManager.create({ size: 10, title: "EndPilot virtual test" });
    storage.setItem(0, new ItemStack("minecraft:apple", 5));
    const inventory = player.getComponent("minecraft:inventory").container;
    inventory.setItem(4);
    inventory.setItem(5, new ItemStack("minecraft:stick", 7));
    storage.open(player);
    report("open", { size: storage.size, title: storage.title });
    system.runTimeout(() => {
      storage.setItem(9, new ItemStack("minecraft:carrot", 3));
      report("script-update", { slot: 9, item: item(storage.getItem(9)) });
    }, 50);
  }, 35);
});

world.afterEvents.virtualContainerItemChange.subscribe(event => {
  if (event.container.title !== storage?.title) return;
  report("player-move", { slot: event.slot, before: item(event.beforeItemStack), after: item(event.itemStack) });
});

world.afterEvents.virtualContainerClose.subscribe(event => {
  if (event.container.title !== storage?.title) return;
  const player = event.player;
  const inventory = player.isValid ? player.getComponent("minecraft:inventory").container : null;
  report("close", {
    reason: event.reason, contents: event.items.map(item),
    playerSlots: [item(inventory?.getItem(4)), item(inventory?.getItem(5))]
  });
  if (phase++ !== 0 || !player.isValid) return;
  system.runTimeout(() => {
    storage.open(player);
    report("reopen");
    system.runTimeout(() => {
      report("server-close-request", { requested: storage.close(player) });
    }, 70);
  }, 25);
});
