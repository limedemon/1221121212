import subprocess, sys

# ── Авто-установка ────────────────────────────────────────────────────────────
def _install():
    try:
        import aiogram
        assert tuple(int(x) for x in aiogram.__version__.split(".")[:2]) >= (3, 0)
        import aiosqlite  # noqa
    except (ImportError, AssertionError):
        print("Устанавливаю зависимости...")
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "aiogram>=3.0,<4.0", "aiosqlite", "-q"]
        )
_install()

# ── Импорты ───────────────────────────────────────────────────────────────────
import asyncio, logging
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

# ── Настройки ─────────────────────────────────────────────────────────────────
TOKEN = "8999244918:AAHXEXxeAZT3HeeCh9Txl0cR3tUhXqWfIE0"
ADMIN_IDS = []   # заполняется из БД при старте; первый написавший автоматически становится админом
DB_PATH   = "bot.db"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=TOKEN)
dp  = Dispatcher(storage=MemoryStorage())


# ── База данных ───────────────────────────────────────────────────────────────
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS categories (
                id   INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                link TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sub_channels (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                title      TEXT NOT NULL,
                link       TEXT NOT NULL,
                channel_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY
            );
        """)
        await db.commit()
    # Загружаем сохранённых админов в память
    rows = await q("SELECT user_id FROM admins")
    for (uid,) in rows:
        if uid not in ADMIN_IDS:
            ADMIN_IDS.append(uid)


async def add_admin(user_id):
    ADMIN_IDS.append(user_id)
    await ex("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))

async def q(sql, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(sql, params) as cur:
            return await cur.fetchall()

async def ex(sql, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(sql, params)
        await db.commit()


# ── FSM-состояния ─────────────────────────────────────────────────────────────
class CatS(StatesGroup):
    add_name  = State()
    add_link  = State()
    edit_pick = State()
    edit_name = State()
    edit_link = State()
    del_pick  = State()

class ChanS(StatesGroup):
    add_link  = State()
    edit_pick = State()
    edit_link = State()
    del_pick  = State()


# ── Клавиатуры ────────────────────────────────────────────────────────────────
def btn(text, cb=None, url=None):
    if url:
        return InlineKeyboardButton(text=text, url=url)
    return InlineKeyboardButton(text=text, callback_data=cb)

def ik(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))

def kb_granted(cats, admin):
    rows = [[btn(name, url=link)] for _, name, link in cats]
    if admin:
        rows.append([btn("⚙️ Панель управления", cb="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

def kb_denied(not_subs):
    rows = [[btn(title, url=link)] for title, link in not_subs]
    rows.append([btn("✅ Проверить подписки", cb="check_subs")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_admin():
    return ik(
        [btn("📁 Категории",           cb="mgr_cats")],
        [btn("📢 Каналы для подписки", cb="mgr_chans")],
    )

def kb_cats():
    return ik(
        [btn("➕ Добавить",  cb="cat_add")],
        [btn("✏️ Изменить", cb="cat_edit")],
        [btn("🗑 Удалить",   cb="cat_del")],
        [btn("◀️ Назад",    cb="admin_panel")],
    )

def kb_chans():
    return ik(
        [btn("➕ Добавить",  cb="chan_add")],
        [btn("✏️ Изменить", cb="chan_edit")],
        [btn("🗑 Удалить",   cb="chan_del")],
        [btn("◀️ Назад",    cb="admin_panel")],
    )

def kb_pick(items, pfx, back):
    rows = [[btn(label, cb=f"{pfx}:{iid}")] for iid, label in items]
    rows.append([btn("◀️ Назад", cb=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_skip(back):
    return ik([btn("⏭ Пропустить", cb="skip")], [btn("❌ Отмена", cb=back)])

def kb_cancel(back):
    return ik([btn("❌ Отмена", cb=back)])


# ── Вспомогательные функции ───────────────────────────────────────────────────
async def check_subs(user_id):
    channels = await q("SELECT title, link, channel_id FROM sub_channels")
    result = []
    for title, link, cid in channels:
        try:
            m = await bot.get_chat_member(cid, user_id)
            if m.status in ("left", "kicked", "banned"):
                result.append((title, link))
        except Exception:
            result.append((title, link))
    return result


async def resolve_channel(text):
    """Принимает @username или ссылку, возвращает (title, link, channel_id).
    Проверяет, что бот является администратором."""
    t = text.strip()
    if "t.me/" in t:
        slug = t.split("t.me/")[1].split("/")[0].split("?")[0]
        if slug.startswith("+"):
            raise ValueError("Приватные ссылки-приглашения не поддерживаются. Используйте @username.")
        username = "@" + slug
    elif t.startswith("@"):
        username = t
    else:
        username = "@" + t

    try:
        chat = await bot.get_chat(username)
    except Exception as e:
        raise ValueError(f"Не удалось найти канал/группу: {e}")

    me = await bot.get_me()
    try:
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in ("administrator", "creator"):
            raise ValueError("Бот не является администратором в этом канале/группе.")
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Бот не найден в канале или нет прав: {e}")

    title = chat.title or username
    link  = f"https://t.me/{username.lstrip('@')}"
    return title, link, str(chat.id)


async def show_check(msg=None, cb=None):
    user_id = (msg or cb).from_user.id
    admin   = user_id in ADMIN_IDS
    not_sub = [] if admin else await check_subs(user_id)
    cats    = await q("SELECT id, name, link FROM categories ORDER BY id")

    if not not_sub:
        text = "❇️Доступ разрешен❇️"
        kb   = kb_granted(cats, admin)
        if msg:
            await msg.answer(text, reply_markup=kb)
        else:
            await cb.message.edit_text(text, reply_markup=kb)
    else:
        text = "⛔️Доступ запрещен⛔️\nДля разблокировки необходимо подписаться на каналы:"
        kb   = kb_denied(not_sub)
        if msg:
            await msg.answer(text, reply_markup=kb)
        else:
            await cb.message.edit_text(text, reply_markup=kb)


# ── Пользовательские хэндлеры ─────────────────────────────────────────────────
async def maybe_promote_first(user_id):
    if not ADMIN_IDS:
        await add_admin(user_id)
        return True
    return False


@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    promoted = await maybe_promote_first(message.from_user.id)
    if promoted:
        await message.answer("👑 Вы стали администратором бота (первый пользователь).")
    await show_check(msg=message)


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await message.answer("⚙️ Панель управления", reply_markup=kb_admin())


@dp.callback_query(F.data == "check_subs")
async def cb_check_subs(cb: CallbackQuery):
    await cb.answer()
    await show_check(cb=cb)


@dp.message(StateFilter(None))
async def unknown_msg(message: Message):
    await maybe_promote_first(message.from_user.id)
    await show_check(msg=message)


# ── Панель администратора ─────────────────────────────────────────────────────
@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Нет доступа", show_alert=True)
    await state.clear()
    await cb.message.edit_text("⚙️ Панель управления", reply_markup=kb_admin())
    await cb.answer()


@dp.callback_query(F.data == "mgr_cats")
async def cb_mgr_cats(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Нет доступа", show_alert=True)
    await state.clear()
    await cb.message.edit_text("📁 Управление категориями", reply_markup=kb_cats())
    await cb.answer()


@dp.callback_query(F.data == "mgr_chans")
async def cb_mgr_chans(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Нет доступа", show_alert=True)
    await state.clear()
    await cb.message.edit_text("📢 Управление каналами для подписки", reply_markup=kb_chans())
    await cb.answer()


# ── Категории: добавление ─────────────────────────────────────────────────────
@dp.callback_query(F.data == "cat_add")
async def cb_cat_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CatS.add_name)
    await cb.message.edit_text("Введите название категории:", reply_markup=kb_cancel("mgr_cats"))
    await cb.answer()

@dp.message(CatS.add_name)
async def on_cat_add_name(msg: Message, state: FSMContext):
    await state.update_data(name=msg.text.strip())
    await state.set_state(CatS.add_link)
    await msg.answer("Отправьте ссылку (куда ведёт кнопка категории):", reply_markup=kb_cancel("mgr_cats"))

@dp.message(CatS.add_link)
async def on_cat_add_link(msg: Message, state: FSMContext):
    data = await state.get_data()
    await ex("INSERT INTO categories (name, link) VALUES (?, ?)", (data["name"], msg.text.strip()))
    await state.clear()
    await msg.answer(f"✅ Категория «{data['name']}» добавлена!", reply_markup=kb_cats())


# ── Категории: редактирование ─────────────────────────────────────────────────
@dp.callback_query(F.data == "cat_edit")
async def cb_cat_edit(cb: CallbackQuery, state: FSMContext):
    cats = await q("SELECT id, name FROM categories ORDER BY id")
    if not cats:
        return await cb.answer("Категорий пока нет", show_alert=True)
    await state.set_state(CatS.edit_pick)
    await cb.message.edit_text("Выберите категорию:", reply_markup=kb_pick(cats, "ep_cat", "mgr_cats"))
    await cb.answer()

@dp.callback_query(CatS.edit_pick, F.data.startswith("ep_cat:"))
async def cb_cat_edit_pick(cb: CallbackQuery, state: FSMContext):
    await state.update_data(eid=int(cb.data.split(":")[1]))
    await state.set_state(CatS.edit_name)
    await cb.message.edit_text("Новое название (или Пропустить):", reply_markup=kb_skip("mgr_cats"))
    await cb.answer()

@dp.callback_query(CatS.edit_name, F.data == "skip")
async def cb_cat_skip_name(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CatS.edit_link)
    await cb.message.edit_text("Новая ссылка (или Пропустить):", reply_markup=kb_skip("mgr_cats"))
    await cb.answer()

@dp.message(CatS.edit_name)
async def on_cat_edit_name(msg: Message, state: FSMContext):
    await state.update_data(new_name=msg.text.strip())
    await state.set_state(CatS.edit_link)
    await msg.answer("Новая ссылка (или Пропустить):", reply_markup=kb_skip("mgr_cats"))

@dp.callback_query(CatS.edit_link, F.data == "skip")
async def cb_cat_skip_link(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("new_name"):
        await ex("UPDATE categories SET name=? WHERE id=?", (data["new_name"], data["eid"]))
    await state.clear()
    await cb.message.edit_text("✅ Категория обновлена!", reply_markup=kb_cats())
    await cb.answer()

@dp.message(CatS.edit_link)
async def on_cat_edit_link(msg: Message, state: FSMContext):
    data = await state.get_data()
    if data.get("new_name"):
        await ex("UPDATE categories SET name=? WHERE id=?", (data["new_name"], data["eid"]))
    await ex("UPDATE categories SET link=? WHERE id=?", (msg.text.strip(), data["eid"]))
    await state.clear()
    await msg.answer("✅ Категория обновлена!", reply_markup=kb_cats())


# ── Категории: удаление ───────────────────────────────────────────────────────
@dp.callback_query(F.data == "cat_del")
async def cb_cat_del(cb: CallbackQuery, state: FSMContext):
    cats = await q("SELECT id, name FROM categories ORDER BY id")
    if not cats:
        return await cb.answer("Категорий пока нет", show_alert=True)
    await state.set_state(CatS.del_pick)
    await cb.message.edit_text("Выберите категорию для удаления:", reply_markup=kb_pick(cats, "dp_cat", "mgr_cats"))
    await cb.answer()

@dp.callback_query(CatS.del_pick, F.data.startswith("dp_cat:"))
async def cb_cat_del_pick(cb: CallbackQuery, state: FSMContext):
    await ex("DELETE FROM categories WHERE id=?", (int(cb.data.split(":")[1]),))
    await state.clear()
    await cb.message.edit_text("✅ Категория удалена!", reply_markup=kb_cats())
    await cb.answer()


# ── Каналы подписки: добавление ───────────────────────────────────────────────
@dp.callback_query(F.data == "chan_add")
async def cb_chan_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(ChanS.add_link)
    await cb.message.edit_text(
        "Отправьте @username или ссылку канала/группы.\n"
        "⚠️ Бот должен быть администратором там.",
        reply_markup=kb_cancel("mgr_chans")
    )
    await cb.answer()

@dp.message(ChanS.add_link)
async def on_chan_add(msg: Message, state: FSMContext):
    try:
        title, link, cid = await resolve_channel(msg.text)
    except ValueError as e:
        return await msg.answer(f"❌ {e}\n\nПопробуйте снова:", reply_markup=kb_cancel("mgr_chans"))
    await ex("INSERT INTO sub_channels (title, link, channel_id) VALUES (?,?,?)", (title, link, cid))
    await state.clear()
    await msg.answer(f"✅ Канал «{title}» добавлен!", reply_markup=kb_chans())


# ── Каналы подписки: редактирование ──────────────────────────────────────────
@dp.callback_query(F.data == "chan_edit")
async def cb_chan_edit(cb: CallbackQuery, state: FSMContext):
    chans = await q("SELECT id, title FROM sub_channels ORDER BY id")
    if not chans:
        return await cb.answer("Каналов пока нет", show_alert=True)
    await state.set_state(ChanS.edit_pick)
    await cb.message.edit_text("Выберите канал:", reply_markup=kb_pick(chans, "ep_chan", "mgr_chans"))
    await cb.answer()

@dp.callback_query(ChanS.edit_pick, F.data.startswith("ep_chan:"))
async def cb_chan_edit_pick(cb: CallbackQuery, state: FSMContext):
    await state.update_data(eid=int(cb.data.split(":")[1]))
    await state.set_state(ChanS.edit_link)
    await cb.message.edit_text(
        "Новый @username или ссылка (или Пропустить):",
        reply_markup=kb_skip("mgr_chans")
    )
    await cb.answer()

@dp.callback_query(ChanS.edit_link, F.data == "skip")
async def cb_chan_skip(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("Изменения не внесены.", reply_markup=kb_chans())
    await cb.answer()

@dp.message(ChanS.edit_link)
async def on_chan_edit(msg: Message, state: FSMContext):
    try:
        title, link, cid = await resolve_channel(msg.text)
    except ValueError as e:
        return await msg.answer(f"❌ {e}\n\nПопробуйте снова:", reply_markup=kb_skip("mgr_chans"))
    data = await state.get_data()
    await ex("UPDATE sub_channels SET title=?, link=?, channel_id=? WHERE id=?",
             (title, link, cid, data["eid"]))
    await state.clear()
    await msg.answer(f"✅ Канал обновлён на «{title}»!", reply_markup=kb_chans())


# ── Каналы подписки: удаление ─────────────────────────────────────────────────
@dp.callback_query(F.data == "chan_del")
async def cb_chan_del(cb: CallbackQuery, state: FSMContext):
    chans = await q("SELECT id, title FROM sub_channels ORDER BY id")
    if not chans:
        return await cb.answer("Каналов пока нет", show_alert=True)
    await state.set_state(ChanS.del_pick)
    await cb.message.edit_text("Выберите канал для удаления:", reply_markup=kb_pick(chans, "dp_chan", "mgr_chans"))
    await cb.answer()

@dp.callback_query(ChanS.del_pick, F.data.startswith("dp_chan:"))
async def cb_chan_del_pick(cb: CallbackQuery, state: FSMContext):
    await ex("DELETE FROM sub_channels WHERE id=?", (int(cb.data.split(":")[1]),))
    await state.clear()
    await cb.message.edit_text("✅ Канал удалён!", reply_markup=kb_chans())
    await cb.answer()


# ── Запуск ────────────────────────────────────────────────────────────────────
async def main():
    await init_db()
    print("✅ Бот запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
