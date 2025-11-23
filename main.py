import discord
from discord.ext import commands, tasks
from discord.ui import Button, View
import random
import asyncio
import re
import json
import os
import asyncpg
import logging
from datetime import datetime
from typing import Dict, List, Set, Optional
from flask import Flask
from threading import Thread

# Suppress Flask logs
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

app = Flask('')

@app.route('/')
def home():
    return "🚀 Protocol: Betrayal is ONLINE"

@app.route('/health')
def health():
    return {"status": "healthy", "bot": "online"}, 200

def run():
    app.run(host='0.0.0.0', port=8080)

def keep_alive():
    t = Thread(target=run)
    t.start()


# --- LOGGING SETUP ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger("BetrayalBot")

# --- CONFIGURATION & ENV VARS ---
TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")

if not TOKEN:
    logger.critical("❌ BOT_TOKEN environment variable not set.")
    exit(1)
if not DATABASE_URL:
    logger.critical("❌ DATABASE_URL environment variable not set.")
    exit(1)

# --- GAME CONSTANTS ---
MIN_PLAYERS_TO_START = 4
ROUND_DURATION_MINUTES = 45
KILL_COOLDOWN_SECONDS = 300
VENT_COOLDOWN_SECONDS = 30
DISCUSSION_TIME_SECONDS = 90
VOTING_TIME_SECONDS = 30
MAX_TASKS_PER_PLAYER = 4

# --- INTENTS ---
intents = discord.Intents.default()
intents.members = True
intents.message_content = True

# --- LOCATIONS ---
ROOMS = ["Electrical", "Medbay", "Admin", "Reactor", "Navigation", "O2", "Shields", "Storage"]

# --- HELPER: SAFE DATETIME PARSING ---
def _parse_dt(s):
    try:
        return datetime.fromisoformat(s) if s else None
    except Exception:
        return None

# --- DATABASE MANAGER (PostgreSQL) ---
class DatabaseManager:
    def __init__(self):
        self.pool = None

    async def connect(self):
        try:
            self.pool = await asyncpg.create_pool(DATABASE_URL)
            async with self.pool.acquire() as conn:
                await conn.execute('''
                    CREATE TABLE IF NOT EXISTS games (
                        guild_id BIGINT PRIMARY KEY,
                        channel_id BIGINT,
                        state_json JSONB
                    )
                ''')
            logger.info("✅ Connected to PostgreSQL.")
        except Exception as e:
            logger.error(f"❌ Database Connection Failed: {e}")
            raise e

    async def close(self):
        if self.pool:
            await self.pool.close()
            logger.info("🔒 Database connection closed.")

    async def save_game(self, game):
        if not game or not self.pool: return
        
        data = {
            "active": game.active,
            "lobby_open": game.lobby_open,
            "game_ended": game.game_ended,
            "start_time": game.start_time.isoformat() if game.start_time else None,
            "status_message_id": game.status_message_id,
            "players": {str(k): v for k, v in game.players.items()},
            "player_names": {str(k): v for k, v in game.player_names.items()},
            "emergency_meetings_left": {str(k): v for k, v in game.emergency_meetings_left.items()},
            "player_task_counts": {str(k): v for k, v in game.player_task_counts.items()},
            "last_known_location": {str(k): v for k, v in game.last_known_location.items()},
            "tasks_completed": game.tasks_completed,
            "total_tasks": game.total_tasks,
            "security_logs": game.security_logs,
            "lights_sabotaged": game.lights_sabotaged,
            "reactor_critical": game.reactor_critical,
            "o2_critical": game.o2_critical,
            "o2_codes": game.o2_codes,
            "comms_sabotaged": game.comms_sabotaged,
            "impostor_cooldowns": {str(k): v.isoformat() for k, v in game.impostor_cooldowns.items()},
            "vent_cooldowns": {str(k): v.isoformat() for k, v in game.vent_cooldowns.items()},
            "is_vented": {str(k): v for k, v in game.is_vented.items()},
        }
        
        async with self.pool.acquire() as conn:
            await conn.execute('''
                INSERT INTO games (guild_id, channel_id, state_json)
                VALUES ($1, $2, $3)
                ON CONFLICT (guild_id) 
                DO UPDATE SET state_json = $3
            ''', game.guild_id, game.channel_id, json.dumps(data))

    async def delete_game(self, guild_id):
        if not self.pool: return
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM games WHERE guild_id = $1", guild_id)

    async def load_all_games(self):
        if not self.pool: return []
        async with self.pool.acquire() as conn:
            return await conn.fetch("SELECT guild_id, channel_id, state_json FROM games")

db = DatabaseManager()

# --- GAME STATE ---
class GameState:
    def __init__(self, guild_id, channel_id):
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.active = False
        self.lobby_open = True
        self.start_time = None
        self.game_ended = False
        self.status_message_id: Optional[int] = None
        
        self.lock = asyncio.Lock()
        
        # Data
        self.players: Dict[int, str] = {} 
        self.player_names: Dict[int, str] = {}
        self.emergency_meetings_left: Dict[int, int] = {} 
        self.player_task_counts: Dict[int, int] = {} 
        self.last_known_location: Dict[int, str] = {} 
        
        # Mechanics
        self.tasks_completed = 0
        self.total_tasks = 0 
        self.impostor_cooldowns: Dict[int, datetime] = {}
        self.vent_cooldowns: Dict[int, datetime] = {}
        self.is_vented: Dict[int, bool] = {} 
        self.security_logs: List[str] = [] 
        
        # Sabotage
        self.lights_sabotaged = False
        self.comms_sabotaged = False
        
        self.reactor_critical = False
        self.reactor_fixers: Set[int] = set()
        self.reactor_message_id = None
        
        self.o2_critical = False
        self.o2_codes: List[str] = [] 
        
        # Voting (Transient)
        self.meeting_active = False
        self.votes: Dict[int, int] = {} 

    @classmethod
    def from_json(cls, guild_id, channel_id, json_obj):
        """Factory method to rebuild state from JSON (or Dict)."""
        data = json_obj if isinstance(json_obj, dict) else json.loads(json_obj)
        
        game = cls(guild_id, channel_id)
        
        game.active = data.get("active", False)
        game.lobby_open = data.get("lobby_open", True)
        game.game_ended = data.get("game_ended", False)
        game.status_message_id = data.get("status_message_id")
        
        st = data.get("start_time")
        game.start_time = _parse_dt(st)
        
        game.players = {int(k): v for k, v in data.get("players", {}).items()}
        game.player_names = {int(k): v for k, v in data.get("player_names", {}).items()}
        game.emergency_meetings_left = {int(k): v for k, v in data.get("emergency_meetings_left", {}).items()}
        game.player_task_counts = {int(k): v for k, v in data.get("player_task_counts", {}).items()}
        game.last_known_location = {int(k): v for k, v in data.get("last_known_location", {}).items()}
        game.is_vented = {int(k): v for k, v in data.get("is_vented", {}).items()}
        
        game.tasks_completed = data.get("tasks_completed", 0)
        game.total_tasks = data.get("total_tasks", 0)
        game.security_logs = data.get("security_logs", [])
        
        game.lights_sabotaged = data.get("lights_sabotaged", False)
        game.reactor_critical = data.get("reactor_critical", False)
        game.o2_critical = data.get("o2_critical", False)
        game.o2_codes = data.get("o2_codes", [])
        game.comms_sabotaged = data.get("comms_sabotaged", False)
        
        game.impostor_cooldowns = {int(k): _parse_dt(v) for k, v in data.get("impostor_cooldowns", {}).items()}
        game.vent_cooldowns = {int(k): _parse_dt(v) for k, v in data.get("vent_cooldowns", {}).items()}
        
        return game

# GLOBAL REGISTRIES
games: Dict[int, GameState] = {}         
player_to_game: Dict[int, int] = {}      

def get_game(guild_id) -> Optional[GameState]:
    return games.get(guild_id)

# --- BACKGROUND TASKS FOR SABOTAGES ---

async def reactor_countdown(guild_id, msg_id):
    await asyncio.sleep(45)
    game = get_game(guild_id)
    if not game: return
    should_end = False
    
    async with game.lock:
        if game.active and game.reactor_critical and game.reactor_message_id == msg_id:
            game.reactor_critical = False 
            should_end = True
            await db.save_game(game)
            
    if should_end:
        await end_game(game, "IMPOSTOR")

async def o2_countdown(guild_id):
    await asyncio.sleep(60)
    game = get_game(guild_id)
    if not game: return
    should_end = False
    
    async with game.lock:
        if game.active and game.o2_critical:
            game.o2_critical = False
            should_end = True
            await db.save_game(game)
            
    if should_end:
        await end_game(game, "IMPOSTOR")

async def comms_recovery(guild_id):
    await asyncio.sleep(60)
    game = get_game(guild_id)
    if not game: return
    
    channel = bot.get_channel(game.channel_id)
    async with game.lock:
        if game.active and game.comms_sabotaged:
            game.comms_sabotaged = False
            await db.save_game(game)
            if channel:
                try: await channel.send("📡 Comms backup online.")
                except: pass

# --- BOT CLASS & SETUP ---
class BetrayalBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix='!', intents=intents)

    async def setup_hook(self):
        await db.connect()
        self.add_view(PersistentJoinView())
        
        # Load State
        rows = await db.load_all_games()
        logger.info(f"🔄 Restoring {len(rows)} games from Postgres...")
        
        for r in rows:
            guild_id = r['guild_id']
            channel_id = r['channel_id']
            state_json = r['state_json']
            
            try:
                game = GameState.from_json(guild_id, channel_id, state_json)
                games[guild_id] = game
                
                for pid in game.players.keys():
                    player_to_game[pid] = guild_id
                
                try:
                    channel = await self.fetch_channel(channel_id)
                except Exception:
                    channel = None 

                if game.active and channel:
                    if game.meeting_active:
                        game.meeting_active = False
                        await channel.send("⚠️ **System Reboot:** Meeting interrupted. Please call `!emergency` again.")
                    
                    if game.reactor_critical or game.o2_critical:
                        game.reactor_critical = False
                        game.o2_critical = False
                        await channel.send("⚠️ **System Reboot:** Critical sabotages stabilized.")
                        await db.save_game(game)
                        
            except Exception as e:
                logger.error(f"❌ Failed to load guild {guild_id}: {e}")
        
        # SYNC SLASH COMMANDS
        try:
            synced = await self.tree.sync()
            logger.info(f"✅ Synced {len(synced)} slash commands.")
        except Exception as e:
            logger.error(f"❌ Failed to sync slash commands: {e}")

    async def close(self):
        """Cleanup resources on shutdown."""
        await db.close()
        await super().close()

bot = BetrayalBot()

# --- EVENTS ---

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.send(f"⏳ **Cooldown:** Try again in {int(error.retry_after)}s.", delete_after=5)
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ You don't have permission to do that.", delete_after=5)
    elif isinstance(error, commands.CommandNotFound):
        pass # Ignore command not found for stealth
    else:
        logger.error(f"Command Error: {error}")

@bot.event
async def on_member_remove(member):
    guild_id = player_to_game.get(member.id)
    if not guild_id: return
    
    game = get_game(guild_id)
    if not game:
        del player_to_game[member.id]
        return

    async with game.lock:
        if member.id in game.players:
            logger.info(f"Player {member.id} left server {guild_id}. Converting to ghost.")
            game.players[member.id] = "ghost"
            if member.id in game.reactor_fixers:
                game.reactor_fixers.discard(member.id)
            if member.id in game.votes:
                del game.votes[member.id]
            
            await db.save_game(game)
            
    del player_to_game[member.id]

# --- UI VIEWS ---
class PersistentJoinView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Join Game", style=discord.ButtonStyle.green, emoji="🚀", custom_id="persistent_join_btn")
    async def join_button(self, interaction: discord.Interaction, button: Button):
        game = get_game(interaction.guild_id)
        
        if not game:
            await interaction.response.send_message("❌ Game not active.", ephemeral=True)
            return

        if not game.lobby_open:
            await interaction.response.send_message("🔒 Game started!", ephemeral=True)
            return
        
        async with game.lock:
            if interaction.user.id in game.players:
                await interaction.response.send_message("Already joined.", ephemeral=True)
                return

            game.players[interaction.user.id] = "crew"
            game.player_names[interaction.user.id] = interaction.user.display_name
            player_to_game[interaction.user.id] = game.guild_id
            
            channel = bot.get_channel(game.channel_id)
            if channel:
                try: await channel.set_permissions(interaction.user, send_messages=True)
                except Exception: pass

            await db.save_game(game)
        
        await interaction.response.send_message(f"Welcome, {interaction.user.display_name}!", ephemeral=True)

class VotingView(View):
    def __init__(self, game: GameState):
        super().__init__(timeout=VOTING_TIME_SECONDS)
        for pid, role in game.players.items():
            if role != "ghost":
                self.add_item(VoteButton(label=game.player_names[pid], suspect_id=pid))
        self.add_item(VoteButton(label="Skip Vote", suspect_id=-1))

class VoteButton(Button):
    def __init__(self, label, suspect_id):
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.suspect_id = suspect_id

    async def callback(self, interaction: discord.Interaction):
        game = get_game(interaction.guild_id)
        if not game or not game.meeting_active: return

        if game.players.get(interaction.user.id) == "ghost":
            await interaction.response.send_message("Ghosts cannot vote!", ephemeral=True)
            return
        
        async with game.lock:
            if interaction.user.id in game.votes:
                await interaction.response.send_message("Already voted!", ephemeral=True)
                return
            game.votes[interaction.user.id] = self.suspect_id
        
        await interaction.response.send_message(f"Vote cast.", ephemeral=True)

# --- HYBRID PUBLIC COMMANDS ---

@bot.event
async def on_ready():
    logger.info(f"Protocol: Betrayal v9.0 (Hybrid) online as {bot.user}")
    if not game_loop.is_running():
        game_loop.start()

@bot.hybrid_command(name="lobby", description="Create a new game lobby")
async def lobby(ctx):
    if ctx.guild.id in games:
        await ctx.send("Game already running!")
        return

    overwrites = {
        ctx.guild.default_role: discord.PermissionOverwrite(read_messages=True, send_messages=False),
        ctx.guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True)
    }
    game_channel = await ctx.guild.create_text_channel(f"protocol-betrayal-{random.randint(10,99)}", overwrites=overwrites)
    
    game = GameState(ctx.guild.id, game_channel.id)
    games[ctx.guild.id] = game
    
    async with game.lock:
        await db.save_game(game)
    
    embed = discord.Embed(title="🚀 Protocol: Betrayal", description=f"New round starting!\nChannel: {game_channel.mention}", color=0x00ff00)
    await ctx.send(embed=embed)
    await game_channel.send(embed=discord.Embed(title="Lobby Open", description="Click below to join!"), view=PersistentJoinView())

@bot.hybrid_command(name="forceend", description="Admin: Force end the current game")
@commands.has_permissions(administrator=True)
async def forceend(ctx):
    game = get_game(ctx.guild.id)
    if game:
        await end_game(game, "FORCE_END")
        await ctx.send("Game force-ended.")
    else:
        await ctx.send("No active game found.", ephemeral=True)

@bot.hybrid_command(name="start", description="Start the game (Requires 4+ players)")
async def start(ctx):
    game = get_game(ctx.guild.id)
    if not game or not game.lobby_open: 
        await ctx.send("No open lobby found.", ephemeral=True)
        return

    if len(game.players) < MIN_PLAYERS_TO_START:
        await ctx.send(f"Need {MIN_PLAYERS_TO_START} players.", ephemeral=True)
        return

    async with game.lock:
        game.lobby_open = False
        game.active = True
        game.start_time = datetime.now()
        game.total_tasks = len(game.players) * MAX_TASKS_PER_PLAYER
        
        player_ids = list(game.players.keys())
        impostor = random.choice(player_ids)
        game.players[impostor] = "impostor"
        
        for pid in player_ids:
            player_to_game[pid] = game.guild_id
            game.emergency_meetings_left[pid] = 1
            game.player_task_counts[pid] = 0
            game.is_vented[pid] = False
            game.last_known_location[pid] = "Cafeteria"
        
        await db.save_game(game)

    channel = bot.get_channel(game.channel_id)
    for pid in player_ids:
        user = ctx.guild.get_member(pid)
        if user:
            try:
                await channel.set_permissions(user, send_messages=True)
                msg = "🤫 **YOU ARE THE IMPOSTOR**" if pid == impostor else "🧑‍🚀 **YOU ARE A CREWMATE**"
                await user.send(msg)
            except: pass

    await post_status(channel, game)
    await ctx.send(f"🚀 **GAME STARTED!**\n**1 Impostor** among us.")

# --- SECRET PREFIX COMMANDS (Impostor/DM Only) ---

@bot.command()
@commands.cooldown(1, 3, commands.BucketType.user)
async def kill(ctx, target_input: str):
    if not isinstance(ctx.channel, discord.DMChannel): return
    guild_id = player_to_game.get(ctx.author.id)
    if not guild_id: return
    game = get_game(guild_id)
    if not game or not game.active or game.players.get(ctx.author.id) != "impostor": return

    match = re.search(r'<@!?(\d+)>', target_input)
    target_id = int(match.group(1)) if match else (int(target_input) if target_input.isdigit() else None)
    if not target_id: return

    now = datetime.now()
    loc = "Unknown"
    
    async with game.lock:
        if game.is_vented.get(ctx.author.id):
            await ctx.send("❌ Can't kill from vent.")
            return
        
        last_kill = game.impostor_cooldowns.get(ctx.author.id)
        if last_kill:
            rem = KILL_COOLDOWN_SECONDS - (now - last_kill).total_seconds()
            if rem > 0:
                await ctx.send(f"🔪 Cooldown: {int(rem)}s")
                return

        if target_id not in game.players or game.players[target_id] == "ghost":
            await ctx.send("Invalid target.")
            return

        game.players[target_id] = "ghost"
        game.impostor_cooldowns[ctx.author.id] = now
        loc = game.last_known_location.get(target_id, "Unknown")
        
        await db.save_game(game)

    await ctx.send("💀 Target eliminated.")
    channel = bot.get_channel(game.channel_id)
    if channel:
        try: await channel.send(f"💀 **DEAD BODY REPORTED!**\nVictim: <@{target_id}>\nLast seen: **{loc}**\nType `!report`!")
        except: pass

@bot.command()
@commands.cooldown(1, 3, commands.BucketType.user)
async def fake(ctx):
    if not isinstance(ctx.channel, discord.DMChannel): return
    guild_id = player_to_game.get(ctx.author.id)
    if not guild_id: return
    game = get_game(guild_id)

    if game.players.get(ctx.author.id) != "impostor": return
    
    room = random.choice(ROOMS)
    timestamp = datetime.now().strftime("%H:%M")
    
    async with game.lock:
        game.security_logs.append(f"[{timestamp}] {ctx.author.display_name} - Task in {room}")
        if len(game.security_logs) > 10: game.security_logs.pop(0)
        game.last_known_location[ctx.author.id] = room 
        await db.save_game(game)
    
    await ctx.send(f"✅ Fake log added ({room}).")

@bot.command()
@commands.cooldown(1, 3, commands.BucketType.user)
async def vent(ctx):
    if not isinstance(ctx.channel, discord.DMChannel): return
    guild_id = player_to_game.get(ctx.author.id)
    if not guild_id: return
    game = get_game(guild_id)
    if game.players.get(ctx.author.id) != "impostor": return
    
    now = datetime.now()
    msg = ""
    async with game.lock:
        current_state = game.is_vented.get(ctx.author.id, False)
        if not current_state:
            last_vent = game.vent_cooldowns.get(ctx.author.id)
            if last_vent:
                rem = VENT_COOLDOWN_SECONDS - (now - last_vent).total_seconds()
                if rem > 0:
                    await ctx.send(f"❌ Vent Cooldown: {int(rem)}s")
                    return
            game.is_vented[ctx.author.id] = True
            game.vent_cooldowns[ctx.author.id] = now
            msg = "💨 Vented (Hidden)."
        else:
            game.is_vented[ctx.author.id] = False
            msg = "💨 Exited vent."
        await db.save_game(game)
            
    await ctx.send(msg)

@bot.command()
@commands.cooldown(1, 3, commands.BucketType.user)
async def selfreport(ctx):
    if not isinstance(ctx.channel, discord.DMChannel): return
    guild_id = player_to_game.get(ctx.author.id)
    if not guild_id: return
    game = get_game(guild_id)
    if game.players.get(ctx.author.id) != "impostor": return
    if not game.active or game.meeting_active: return

    await ctx.send("📢 You called a self-report.")
    await start_meeting(ctx, game)

@bot.command()
@commands.cooldown(1, 3, commands.BucketType.user)
async def sabotage(ctx, sabotage_type: str):
    if not isinstance(ctx.channel, discord.DMChannel): return
    guild_id = player_to_game.get(ctx.author.id)
    if not guild_id: return
    game = get_game(guild_id)
    if game.players.get(ctx.author.id) != "impostor": return

    channel = bot.get_channel(game.channel_id)
    if not channel: return

    if sabotage_type == "lights":
        async with game.lock:
            game.lights_sabotaged = True
            await db.save_game(game)
        await channel.send("💡 **SABOTAGE: LIGHTS OUT!** Chat spoiled. Type `!fix`.")
        await ctx.send("Triggered Lights.")

    elif sabotage_type == "reactor":
        async with game.lock:
            if game.reactor_critical or game.o2_critical: return
            game.reactor_critical = True
            game.reactor_fixers = set()
            await db.save_game(game)
        
        embed = discord.Embed(title="🚨 REACTOR MELTDOWN 🚨", description="**CRITICAL FAILURE!**\n45s until destruction.\n**TWO (2) CREWMATES** must react with ☢️!", color=0xff0000)
        msg = await channel.send(embed=embed)
        await msg.add_reaction("☢️")
        
        async with game.lock: 
            game.reactor_message_id = msg.id
            await db.save_game(game)
        
        await ctx.send("Triggered Reactor.")
        bot.loop.create_task(reactor_countdown(game.guild_id, msg.id))

    elif sabotage_type == "o2":
        async with game.lock:
            if game.o2_critical or game.reactor_critical: return
            game.o2_critical = True
            c1, c2 = str(random.randint(1000, 9999)), str(random.randint(1000, 9999))
            game.o2_codes = [c1, c2]
            await db.save_game(game)

        await channel.send(f"💨 **O2 SABOTAGE!** Depletion in 60s!\nCodes: **{c1}** | **{c2}**")
        await ctx.send(f"Triggered O2. Codes: {c1}, {c2}")
        bot.loop.create_task(o2_countdown(game.guild_id))
        
    elif sabotage_type == "comms":
        async with game.lock:
            game.comms_sabotaged = True
            await db.save_game(game)
        await channel.send("📡 **COMMUNICATIONS SABOTAGED!** `!security` logs offline.")
        await ctx.send("Triggered Comms.")
        bot.loop.create_task(comms_recovery(game.guild_id))

# --- HYBRID GENERAL COMMANDS ---

@bot.hybrid_command(name="security", description="View security logs (Admin Table)")
@commands.cooldown(1, 5, commands.BucketType.user)
async def security(ctx):
    game = get_game(ctx.guild.id)
    if not game or not game.active: 
        await ctx.send("No active game.", ephemeral=True)
        return
    
    if game.comms_sabotaged:
        await ctx.send("❌ **ERROR:** Communications offline.")
        return

    if game.players.get(ctx.author.id) == "ghost":
        await ctx.send("👻 Ghost data corrupted.", ephemeral=True)
        return

    log_text = "\n".join(game.security_logs) if game.security_logs else "No recent activity."
    embed = discord.Embed(title="🖥️ Security Logs", description=f"```{log_text}```", color=0x00ff00)
    await ctx.send(embed=embed)

@bot.hybrid_command(name="fix", description="Fix the lights")
@commands.cooldown(1, 3, commands.BucketType.user)
async def fix(ctx):
    game = get_game(ctx.guild.id)
    if game and game.active:
        async with game.lock:
            if game.lights_sabotaged:
                game.lights_sabotaged = False
                await ctx.send(f"💡 **{ctx.author.display_name}** fixed the lights!")
            await db.save_game(game)
    else:
        await ctx.send("No lights to fix.", ephemeral=True)

@bot.hybrid_command(name="emergency", description="Call an emergency meeting")
@commands.cooldown(1, 5, commands.BucketType.user)
async def emergency(ctx):
    game = get_game(ctx.guild.id)
    if not game or not game.active: 
        await ctx.send("No active game.", ephemeral=True)
        return
    
    async with game.lock:
        if game.emergency_meetings_left.get(ctx.author.id, 0) <= 0:
            await ctx.send("❌ Button already used.", ephemeral=True)
            return
        
        if game.reactor_critical or game.o2_critical:
            await ctx.send("❌ Cannot call meeting during Critical Sabotage!", ephemeral=True)
            return

        game.emergency_meetings_left[ctx.author.id] -= 1
        await db.save_game(game)

    await start_meeting(ctx, game)

@bot.hybrid_command(name="report", description="Report a dead body")
@commands.cooldown(1, 5, commands.BucketType.user)
async def report(ctx):
    game = get_game(ctx.guild.id)
    if game and game.active and not game.meeting_active:
        if game.reactor_critical or game.o2_critical:
             await ctx.send("❌ Fix sabotage first!", ephemeral=True)
             return
        await start_meeting(ctx, game)
    else:
        await ctx.send("Cannot report right now.", ephemeral=True)

@bot.hybrid_command(name="scan", description="Visual task to prove innocence")
@commands.cooldown(1, 10, commands.BucketType.user)
async def scan(ctx):
    game = get_game(ctx.guild.id)
    if not game or not game.active: return
    if game.players.get(ctx.author.id) == "crew":
        await complete_task(ctx.channel, game, ctx.author)
        await ctx.send(f"🔍 **{ctx.author.display_name}** submits to scan... **VERIFIED CREWMATE** ✅")
    else:
        await ctx.send("Scan failed.", ephemeral=True)

# --- MEETING SYSTEM ---
async def start_meeting(ctx, game):
    async with game.lock:
        if game.meeting_active: return
        game.meeting_active = True
        game.votes = {}
        await db.save_game(game)
    
    channel = bot.get_channel(game.channel_id)
    if not channel: return

    await channel.send(f"📢 **MEETING** ({DISCUSSION_TIME_SECONDS}s discussion)")
    await asyncio.sleep(DISCUSSION_TIME_SECONDS)
    
    await channel.send(f"🗳️ **VOTE NOW** ({VOTING_TIME_SECONDS}s)")
    view = VotingView(game)
    msg = await channel.send("Vote:", view=view)
    
    await asyncio.sleep(VOTING_TIME_SECONDS)
    await msg.edit(view=None)
    
    await channel.send("📊 **Tallying Votes...**")
    
    summary = []
    tally = {}
    
    if not game.votes:
        await channel.send("No votes. Skipped.")
    else:
        for voter_id, suspect_id in game.votes.items():
            voter = game.player_names.get(voter_id, "Unknown")
            suspect = game.player_names.get(suspect_id, "Skip") if suspect_id != -1 else "Skip"
            summary.append(f"{voter} ➔ {suspect}")
            tally[suspect_id] = tally.get(suspect_id, 0) + 1
        
        await channel.send("**Vote Summary:**\n" + "\n".join(summary))
        
        max_votes = max(tally.values())
        leaders = [k for k, v in tally.items() if v == max_votes]
        
        ejected_id = None
        if len(leaders) > 1:
            await channel.send("🤝 **Tie Vote!** No ejection.")
        else:
            ejected_id = leaders[0]
            if ejected_id == -1:
                await channel.send("Vote Skipped.")
                ejected_id = None

        winner = None
        if ejected_id:
            async with game.lock:
                ejected_name = game.player_names[ejected_id]
                is_impostor = game.players[ejected_id] == "impostor"
                game.players[ejected_id] = "ghost"
                if is_impostor: winner = "CREW"
                await db.save_game(game)
            
            result = "**Was The Impostor** 🔪" if is_impostor else "**Was NOT The Impostor** 🧑‍🚀"
            await channel.send(f"👋 **{ejected_name}** was ejected.\nResult: {result}")
            if winner: 
                await end_game(game, winner)
                return

    async with game.lock:
        game.meeting_active = False
        await db.save_game(game)
    await channel.send("📢 Meeting adjourned.")

# --- EVENTS ---
@bot.event
async def on_message(message):
    if message.author.bot: return
    if message.guild is None: 
        await bot.process_commands(message)
        return

    await bot.process_commands(message)
    game = get_game(message.guild.id)
    if not game or not game.active or game.meeting_active: return
    
    # 1. Lights Out
    if game.lights_sabotaged and message.channel.id == game.channel_id:
        if not message.content.startswith("||") and not message.content.startswith("!"):
            try:
                await message.delete()
                await message.channel.send(f"||**{message.author.display_name}:** {message.content}||")
            except discord.Forbidden: pass
            return

    # 2. O2 Code Entry
    if game.o2_critical and message.channel.id == game.channel_id:
        async with game.lock:
            if message.content in game.o2_codes:
                game.o2_codes.remove(message.content)
                await message.add_reaction("✅")
                if not game.o2_codes:
                    game.o2_critical = False
                    await message.channel.send("💨 **O2 Stabilized!**")
                await db.save_game(game)
            return

    # 3. Vent Logic
    if game.is_vented.get(message.author.id, False) and message.channel.id == game.channel_id:
        try: await message.delete()
        except: pass
        return

    # 4. Task Logic
    if game.players.get(message.author.id) == "crew":
        is_task = message.attachments or "ship" in message.content.lower()
        if is_task: await complete_task(message.channel, game, message.author)

@bot.event
async def on_reaction_add(reaction, user):
    if user.bot: return
    if not getattr(reaction, "message", None) or reaction.message.guild is None: return

    game = get_game(reaction.message.guild.id)
    if not game or not game.active: return
    
    if game.reactor_critical and game.reactor_message_id == reaction.message.id:
        if str(reaction.emoji) == "☢️":
            async with game.lock:
                game.reactor_fixers.add(user.id)
                if len(game.reactor_fixers) >= 2:
                    game.reactor_critical = False
                    channel = bot.get_channel(game.channel_id)
                    await channel.send("✅ **Reactor Stabilized!**")
                await db.save_game(game)

async def complete_task(channel, game, user):
    winner = None
    async with game.lock:
        current = game.player_task_counts.get(user.id, 0)
        if current >= MAX_TASKS_PER_PLAYER: return

        game.player_task_counts[user.id] = current + 1
        game.tasks_completed += 1
        
        room = random.choice(ROOMS)
        timestamp = datetime.now().strftime("%H:%M")
        game.security_logs.append(f"[{timestamp}] {user.display_name} - Task in {room}")
        if len(game.security_logs) > 10: game.security_logs.pop(0)

        if game.tasks_completed >= game.total_tasks: winner = "CREW"
        await db.save_game(game)

    await post_status(channel, game)
    if winner: await end_game(game, winner)

async def post_status(channel, game):
    pct = int((game.tasks_completed / game.total_tasks) * 100) if game.total_tasks > 0 else 0
    filled = pct // 10
    bar = "▓" * filled + "░" * (10 - filled)
    
    embed = discord.Embed(title="🚀 Ship Status", color=0x0099ff)
    embed.add_field(name="Progress", value=f"`[{bar}]` {pct}%")
    
    msg_to_save = None
    if game.status_message_id:
        try:
            msg = await channel.fetch_message(game.status_message_id)
            await msg.edit(embed=embed)
        except:
            msg = await channel.send(embed=embed)
            msg_to_save = msg.id
    else:
        msg = await channel.send(embed=embed)
        msg_to_save = msg.id
        
    if msg_to_save:
        async with game.lock:
            game.status_message_id = msg_to_save
            await db.save_game(game)

@tasks.loop(seconds=60)
async def game_loop():
    for guild_id in list(games.keys()):
        game = games[guild_id]
        if not game.active: continue
        
        winner = None
        async with game.lock:
            # Win Logic
            alive_crew = sum(1 for p in game.players.values() if p == "crew")
            alive_imp = sum(1 for p in game.players.values() if p == "impostor")
            
            if alive_imp >= alive_crew and alive_crew > 0: winner = "IMPOSTOR"
            
            elapsed = (datetime.now() - game.start_time).total_seconds() / 60
            if elapsed > ROUND_DURATION_MINUTES: winner = "CREW"
        
        if winner: await end_game(game, winner)

async def end_game(game, winner):
    async with game.lock:
        if game.game_ended: return
        game.game_ended = True
        game.active = False
    
    await db.delete_game(game.guild_id)
    
    channel = bot.get_channel(game.channel_id)
    if channel:
        msg = "🎉 **CREWMATES WIN!**" if winner == "CREW" else "💀 **IMPOSTOR WINS!**"
        await channel.send(msg)
    
    for pid in list(game.players.keys()):
        if pid in player_to_game: del player_to_game[pid]
    
    await asyncio.sleep(10)
    try: await channel.delete()
    except: pass
    if game.guild_id in games: del games[game.guild_id]

keep_alive()
bot.run(TOKEN)