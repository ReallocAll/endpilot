"""Session-bound feature references and ordered login replay."""


from dataclasses import dataclass
from functools import partial
from typing import Literal
from weakref import ref


from .authentication import (
    _OnlineIdentity,
)
from .beds import Beds
from .blocks import (
    Blocks,
)
from .books import Books
from .boss_bars import BossBars, BossBarsHandler
from .chat import (
    IncomingChat, TextTranslations, _ChatSender,
)
from .collection import (
    _BlockCollector,
)
from .commands import Commands
from .compression import (
    PacketConnection,
)
from .containers import Containers
from .creative_inventory import CreativeInventory
from .enchanting import Enchanting
from .entities import Entities
from .fishing import Fishing, FishingHandler
from .forms import Forms
from .harvest import HarvestTools
from .inventory import (
    Inventory,
)
from .item_registry import _matches_2259_item_registry
from .item_use import ItemUse
from .movement import (
    Movement,
)
from .player_state import (
    PlayerState,
)
from .qa_terrain import _TerrainObserver
from .recipes import RecipeCatalogHandler, Recipes
from .recoverable_error import RecoverableError
from .scoreboard import Scoreboard, ScoreboardHandler
from .signs import Signs
from .terrain_storage import _TerrainWriter
from .titles import Titles, TitlesHandler
from .trading import Trading
from .protocol import RawPacket
from .world_environment import WorldEnvironment
from .world_feedback import (
    WorldFeedback, WorldFeedbackHandler,
)


def _default_scoreboard(packets: PacketConnection, startup: tuple[RawPacket, ...]) -> ScoreboardHandler:
    return Scoreboard(packets, startup)


class _DefaultDisplayHandler:
    pass


_DEFAULT_DISPLAY_HANDLER = _DefaultDisplayHandler()



def joined[T](feature: T | None, *required: object) -> T:
    """Require all collaborators of this action before any side effect."""
    if feature is None or any(item is None for item in required):
        raise RuntimeError("player has not joined")
    return feature


@dataclass(slots=True, eq=False)
class SessionFeatures:
    """One opening's components. Deferred callbacks only observe their own opening."""

    movement: Movement | None = None
    owned_dry_session: object | None = None
    inventory: Inventory | None = None
    books: Books | None = None
    item_use: ItemUse | None = None
    containers: Containers | None = None
    creative: CreativeInventory | None = None
    enchanting: Enchanting | None = None
    blocks: Blocks | None = None
    terrain: _TerrainObserver | None = None
    terrain_writer: _TerrainWriter | None = None
    beds: Beds | None = None
    block_collector: _BlockCollector | None = None
    boss_bars: BossBarsHandler | None = None
    forms: Forms | None = None
    harvest_tools: HarvestTools | None = None
    signs: Signs | None = None
    chat: IncomingChat | None = None
    chat_sender: _ChatSender | None = None
    titles: TitlesHandler | None = None
    commands: Commands | None = None
    entities: Entities | None = None
    fishing: FishingHandler | None = None
    default_fishing: Fishing | None = None
    player_state: PlayerState | None = None
    trading: Trading | None = None
    recipes: Recipes | None = None
    recipe_catalog_handler: RecipeCatalogHandler | None = None
    scoreboard: ScoreboardHandler | None = None
    environment: WorldEnvironment | None = None
    feedback: WorldFeedbackHandler | None = None
    default_feedback: WorldFeedback | None = None


    def assemble(self, bot, session, locale, load_announced_terrain, terrain_storage):
        if terrain_storage is not None:
            self.terrain_writer = terrain_storage._bind(session.packets.protocol.number)
        identity = session.identity
        xuid = identity._xuid if isinstance(identity, _OnlineIdentity) else ""
        session._observe_session_end()
        session.observe_chunk_radius()

        bot_ref, session_ref = ref(bot), ref(session)

        def publish_error(error: RecoverableError) -> None:
            bot, source_session = bot_ref(), session_ref()
            if bot is not None and source_session is not None:
                bot._publish_error(source_session, error)

        reader = self._bind_input(bot, session, identity, xuid, publish_error)
        self._bind_handlers(bot, session, identity, xuid, locale, publish_error)
        self._replay_player(bot, session)
        self._start_world(bot, session, reader, load_announced_terrain)

    @property
    def interaction_idle(self) -> bool:
        return (all(component is not None and component.interaction_idle
                    for component in (self.blocks, self.containers, self.inventory, self.item_use))
                and (self.block_collector is None or self.block_collector.interaction_idle))

    def _bind_input(self, bot, session, identity, xuid, publish_error):
        self.entities = Entities(
            session.packets, item_names=session.item_names if session.item_registry is None else None,
            own_runtime_id=session.player_id, own_entity_id=session.player_unique_id, own_uuid=session.player_uuid,
        )
        # Capture the player state assembled later for this session.
        creative: CreativeInventory | None = None
        self.movement = Movement(
            session.packets, session.player_id,
            input_source=bot._input_source, on_input_sent=bot._on_input_sent, clock=session.clock,
            prediction_enabled=bot._initial_movement_prediction_enabled,
            movement_speed=session.movement_speed, entities=self.entities, _dimensions=session._dimensions,
            _gap_jump_allowed=lambda: self.player_state is not None and self.player_state._gap_jump_allowed(),
            _speed_effect_walk_allowed=lambda speed: self.player_state is not None and self.player_state._speed_effect_walk_allowed(speed),
            _jump_boost_level=lambda: None if self.player_state is None else self.player_state._jump_boost_level(),
            _ascent_jump_boost=lambda: 0 if self.player_state is None else self.player_state._ascent_jump_boost(),
            _navigation_air_supply=lambda: None if self.player_state is None else self.player_state.air_supply,
            _navigation_hunger=lambda: None if self.player_state is None else self.player_state.hunger,
            _prediction_flying=lambda: self.player_state is not None and (
                self.player_state._observed_flying is True or self.player_state._submitted_flying is True
            ),
            _on_input_clock_failure=session._stop_clock_after_input_failure,
        )
        self.movement._bind_player_input()
        if session._owned_dry_capture is not None:
            from ._navigation_owned_session import OwnedDrySession
            self.owned_dry_session = OwnedDrySession(session, session._owned_dry_capture, self.movement)
        # Install the dimension hook and action guard before starting PLAY.
        reader = session._start_play_reader()
        if self.owned_dry_session is not None:
            self.owned_dry_session.bind_reader(reader)
        if bot._inventory_enabled:
            self.inventory = Inventory(
                session.packets, session.player_id,
                game_mode_generation=lambda: None if creative is None else creative._game_mode_generation,
            )
            for raw in session.inventory_packets:
                self.inventory._on_packet(raw)
            self.books = Books(self.inventory, session.item_names, identity.name, _xuid=xuid)
        self.item_use = ItemUse(session.packets, self.movement, self.inventory, session.player_id,
                                 initial_packets=session.item_use_packets)
        session.item_use_packets.clear()
        self.blocks = Blocks(
            session.packets, self.movement, self.inventory,
            hashed_runtime_ids=session.block_network_ids_are_hashes,
            custom_blocks=session.has_custom_blocks,
            _verified_vanilla_palette_protocol=session._verified_vanilla_palette_protocol,
            dimension_id=session.dimension_id,
            player_game_type=session.player_game_type, player_unique_id=session.player_unique_id,
            _publish_error=publish_error,
            _terrain_storage=self.terrain_writer,
        )
        self.movement._predicted_jump_blocks = self.blocks
        if self.inventory is not None:
            self.containers = Containers(
                session.packets, self.movement, self.inventory, entities=self.entities, blocks=self.blocks,
                item_names=session.item_names,
            )
        def observe_game_mode(mode):
            if self.player_state is not None:
                self.player_state._observe_game_mode(mode)

        creative = self.creative = CreativeInventory(
            session.packets, self.inventory, self.containers, session.player_unique_id,
            session.item_names, session.creative_packets, on_game_mode=observe_game_mode,
        )
        self.blocks._game_mode = lambda: creative.game_mode
        self.entities._game_mode = self.blocks._game_mode
        session.creative_packets.clear()
        if self.inventory is not None:
            self.enchanting = Enchanting(
                session.packets, self.containers, self.inventory,
                session.item_names, game_mode=lambda: creative.game_mode,
            )
        self.beds = Beds(session.packets, self.blocks, self.movement, self.inventory,
                          session.player_id, session.bed_packets)
        session.bed_packets.clear()
        return reader

    def _bind_handlers(self, bot, session, identity, xuid, locale, publish_error):
        boss_bars_factory = bot._boss_bars_factory
        if boss_bars_factory is _DEFAULT_DISPLAY_HANDLER:
            self.boss_bars = BossBars(session.packets, session.boss_bar_packets)
        elif callable(boss_bars_factory):
            self.boss_bars = bot._create_builtin_handler(
                session, partial(boss_bars_factory, session.packets, tuple(session.boss_bar_raw_packets)), "boss_bars",
            )
        session.boss_bar_packets.clear()
        session.boss_bar_raw_packets.clear()
        self.forms = Forms(session.packets, session.form_packets)
        session.form_packets.clear()
        if self.inventory is not None:
            self.harvest_tools = HarvestTools(
                self.blocks, self.inventory, self.containers, session.item_names,
                ordinary_mining=bot._ordinary_mining_effects,
            )
        self.signs = Signs(session.packets, self.blocks, self.movement, self.inventory, session.player_id)
        self.chat_sender = _ChatSender(
            session.packets, identity.name, _xuid=xuid, managed_chat_enabled=session.managed_chat_enabled,
            managed_chat_signer=bot._managed_chat_signer,
        )
        chat_factory = bot._chat_factory
        if chat_factory is not None:
            pack_index = session.resource_pack_index
            base_language = bot._chat_languages.get(locale)
            translations = None
            if base_language is not None or pack_index is not None and f"texts/{locale}.lang" in pack_index.resources:
                translations = TextTranslations.from_lang(locale=locale, vanilla_lang=base_language or b"",
                                                           resource_pack_index=pack_index)
            if chat_factory is True:
                self.chat = IncomingChat(
                    session.packets, resource_pack_index=pack_index, translations=translations,
                    managed_chat_verifier=bot._managed_chat_verifier,
                )
            else:
                self.chat = bot._create_builtin_handler(
                    session, partial(chat_factory, session.packets, resource_pack_index=pack_index,
                                     translations=translations), "chat",
                )
            self.chat._start()
        titles_factory = bot._titles_factory
        if titles_factory is _DEFAULT_DISPLAY_HANDLER:
            self.titles = Titles(session.packets, session._end_state, _publish_error=publish_error)
        elif callable(titles_factory):
            self.titles = bot._create_builtin_handler(session, partial(titles_factory, session.packets), "titles")
        self.commands = Commands(
            session.packets, session.identity.uuid, session.player_unique_id,
            initial_catalog_packets=session.command_catalog_packets,
            initial_commands_enabled=session.commands_enabled,
            _on_chat_output=None if self.chat is None else self.chat._on_command_output,
        )
        session.command_catalog_packets.clear()
        self.commands.start()
        if self.harvest_tools is not None:
            self.block_collector = _BlockCollector(
                self.blocks, self.movement, self.entities, self.harvest_tools,
            )

    def _replay_player(self, bot, session):
        creative = self.creative
        def replay_game_mode(packet):
            creative._apply(packet)
            return creative.game_mode

        def glide_boost_tick() -> int | None:
            if (session._dimensions.active is not None or session._end_state.result is not None
                    or session.packets._reader_end_result()[0]):
                return None
            return session.clock._tick_if_open()

        player_state = self.player_state = PlayerState(
            session.packets, session.player_id, unique_id=session.player_unique_id,
            auto_respawn=bot._auto_respawn, initial_packets=session.player_state_packets,
            replay_game_mode=replay_game_mode,
            glide_boost_tick=glide_boost_tick if session.spawned and session.packets.protocol.number == 2225 else None,
            _on_observed_flight=self.movement._invalidate_prediction_pose,
        )
        for raw in session.movement_packets:
            self.movement._on_packet(raw, startup=True)
        dimension_packet_id = session.packets.protocol.binding.ChangeDimensionPacket.ID
        initial_grid_packets = (None if not bot._inventory_enabled
                                or any(raw.packet_id == dimension_packet_id for raw in session.movement_packets)
                                else session.inventory_packets)
        player_state._replay_collision_size(session.movement_packets)
        session.movement_packets.clear()
        session.player_state_packets.clear()
        self.environment = WorldEnvironment(session.packets, session.environment_packets)
        session.environment_packets.clear()
        feedback_factory = bot._feedback_factory
        if feedback_factory is not None:
            default_feedback = WorldFeedback(session.packets, self.blocks, session._end_state)
            if feedback_factory is True:
                self.feedback = default_feedback
            else:
                self.feedback = bot._create_builtin_handler(
                    session, partial(feedback_factory, session.packets, default_feedback), "world_feedback",
                    borrowed_default=default_feedback,
                )
                if self.feedback is not default_feedback:
                    self.default_feedback = default_feedback
        recipe_catalog_option = bot._recipe_catalog_option
        observe_recipe_catalog = recipe_catalog_option is True
        if observe_recipe_catalog or bot._inventory_enabled:
            self.recipes = Recipes(
                session.packets, session.item_names, session.crafting_data_packets if observe_recipe_catalog else (),
                inventory=self.inventory, containers=self.containers, environment=self.environment,
                vanilla_recipe_tags=(session.vanilla_recipe_tags and (
                    session.packets.protocol.number != 2259 or _matches_2259_item_registry(session.item_names)
                )), initial_inventory_packets=initial_grid_packets,
                game_mode_generation=lambda: creative._game_mode_generation,
                _observe_inventory=bot._inventory_enabled, _observe_catalog=observe_recipe_catalog,
            )
        if callable(recipe_catalog_option):
            self.recipe_catalog_handler = bot._create_builtin_handler(
                session, partial(recipe_catalog_option, session.packets, tuple(session.crafting_data_packets)),
                "recipe_catalog",
            )
        session.crafting_data_packets.clear()
        session.inventory_packets.clear()
        scoreboard_factory = bot._scoreboard_factory
        if scoreboard_factory is not None:
            self.scoreboard = bot._create_builtin_handler(
                session, partial(scoreboard_factory, session.packets, tuple(session.scoreboard_packets)), "scoreboard",
            )
        session.scoreboard_packets.clear()

    def _start_world(self, bot, session, reader, load_announced_terrain):
        def block_id_mode() -> Literal["hashed", "sequential"] | None:
            if not session.spawned or session.packets.protocol.number != 2225:
                return None
            if session.block_network_ids_are_hashes:
                return "hashed"
            # Login treats an unverified sequential palette as custom.
            return None if session.has_custom_blocks else "sequential"

        if self.inventory is not None:
            self.trading = Trading(
                session.packets, self.entities, self.movement, self.inventory, self.containers,
                item_names=session.item_names, block_id_mode=block_id_mode,
            )
        self.entities.start()
        for raw in session.entity_packets:
            self.entities._on_packet(raw, startup=True)
        session.entity_packets.clear()
        fishing_factory = bot._fishing_factory
        if fishing_factory is not None:
            default_fishing = Fishing(self.entities, self.item_use, session.item_names, session.player_unique_id)
            if fishing_factory is True:
                self.fishing = default_fishing
            else:
                self.fishing = bot._create_builtin_handler(
                    session, partial(fishing_factory, session.packets, default_fishing), "fishing",
                    borrowed_default=default_fishing,
                )
                if self.fishing is not default_fishing:
                    self.default_fishing = default_fishing
        self.blocks.start(
            observe_block_entity=self.signs._on_block_entity,
            replayed_dimension_packets=session.replayed_dimension_packets,
        )
        session.replayed_dimension_packets.clear()
        self.signs.start()
        if load_announced_terrain:
            bot._start_terrain_loading()
        # Prime the block cache in wire order without replaying raw history.
        terrain_observers = (self.blocks._on_packet,)
        for raw in session.terrain_packets:
            PacketConnection._notify(terrain_observers, raw)
        session.terrain_packets.clear()
        if bot._session is not session:
            return  # The caller reports the invalidated join.
        session.packets.subscribe_reader_end(session._dimensions.close)
        self.movement.start(_reader=reader)


    def stop_handlers(self, close):
        for handler in (
            self.block_collector, self.signs, self.boss_bars, self.forms,
            self.beds, self.blocks, self.creative, self.enchanting, self.containers, self.chat,
            self.titles, self.commands, self.fishing, self.default_fishing, self.trading,
            self.scoreboard, self.feedback, self.default_feedback, self.recipe_catalog_handler,
            self.environment, self.recipes, self.player_state, self.entities, self.item_use,
        ):
            close(handler)
