import os
import sqlite3
import telebot
import threading
import time
from datetime import datetime, timedelta
from telebot import types

TOKEN = os.getenv("BOT_TOKEN", "PASTE_NEW_TOKEN_HERE")
MASTER_IDS = (1496330005, 1152687366)

bot = telebot.TeleBot(TOKEN)

def notify_admins(text, **kwargs):
    for admin_id in MASTER_IDS:
        try:
            bot.send_message(admin_id, text, **kwargs)
        except Exception as exc:
            print(f"Admin notification failed: {admin_id}: {type(exc).__name__}")


def admin_allowed(call):
    if call.from_user.id in MASTER_IDS and call.message and call.message.chat.id == call.from_user.id:
        return True
    bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    return False


# ================= BASE DATA MANAGEMENT =================
def init_db():
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date_time TEXT UNIQUE,
            status TEXT DEFAULT 'free'
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot_id INTEGER,
            client_name TEXT,
            client_phone TEXT,
            client_username TEXT,
            client_chat_id INTEGER,
            service TEXT,
            FOREIGN KEY(slot_id) REFERENCES slots(id)
        )
    ''')
    # Безопасное добавление колонки для старых баз данных
    try:
        cursor.execute("ALTER TABLE bookings ADD COLUMN service TEXT DEFAULT '💅 Маникюр'")
    except sqlite3.OperationalError:
        pass # Если колонка уже есть, бот просто пойдет дальше
        
    conn.commit()
    conn.close()

init_db()

def update_past_slots():
    """Автоматически переводит прошедшие записи в архив, а пустые удаляет"""
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("SELECT id, date_time, status FROM slots WHERE status != 'completed'")
    slots = cursor.fetchall()
    
    now = datetime.now()
    
    for slot in slots:
        slot_id, dt_text, status = slot
        
        try:
            slot_time = datetime.strptime(f"{dt_text}.{now.year}", "%d.%m %H:%M.%Y")
            
            if slot_time.month < now.month and now.month - slot_time.month > 6:
                slot_time = slot_time.replace(year=now.year + 1)

            if slot_time < now:
                # Архивируем и подтвержденные, и зависшие заявки
                if status in ['busy', 'pending']:
                    cursor.execute("UPDATE slots SET status = 'completed' WHERE id = ?", (slot_id,))
                elif status == 'free':
                    cursor.execute("DELETE FROM slots WHERE id = ?", (slot_id,))
        except Exception:
            pass 

    conn.commit()
    conn.close()

# Сортировка окошек: месяц, день, часы, минуты.
def slot_sort_key(date_time):
    try:
        # Високосный год позволяет корректно разобрать и 29.02.
        dt = datetime.strptime(f"{date_time}.2000", "%d.%m %H:%M.%Y")
        return (0, dt.month, dt.day, dt.hour, dt.minute)
    except (ValueError, TypeError):
        # Некорректные старые записи показываем в конце списка.
        return (1, 0, 0, 0, 0)


# ================= ИНТЕРФЕЙС МАСТЕРА (АДМИНКА) =================
def get_master_keyboard():
    """Главное меню для мастера"""
    keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True)
    keyboard.add(types.KeyboardButton("➕ Добавить окошко"), types.KeyboardButton("❌ Удалить окошко"))
    keyboard.add(types.KeyboardButton("🗓 Свободные окошки"), types.KeyboardButton("📋 Посмотреть записи"))
    keyboard.add(types.KeyboardButton("❌ Отменить запись"))
    return keyboard

@bot.message_handler(func=lambda message: message.chat.id in MASTER_IDS and message.text == "❌ Удалить окошко")
def show_slots_for_delete(message):
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("SELECT id, date_time FROM slots WHERE status = 'free'")
    slots = cursor.fetchall()
    slots.sort(key=lambda row: slot_sort_key(row[1]))
    conn.close()

    if not slots:
        bot.send_message(message.chat.id, "У вас нет активных свободных окошек для удаления.")
        return

    keyboard = types.InlineKeyboardMarkup()
    for slot_id, date_time in slots:
        keyboard.add(types.InlineKeyboardButton(text=f"🗑 {date_time}", callback_data=f"delete_{slot_id}"))
    
    bot.send_message(message.chat.id, "Выберите окошко, которое хотите удалить:", reply_markup=keyboard)

@bot.callback_query_handler(func=lambda call: call.data.startswith('delete_'))
def handle_delete_slot(call):
    if not admin_allowed(call):
        return
    slot_id = call.data.split('_')[1]
    bot.answer_callback_query(call.id)

    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("BEGIN IMMEDIATE")
    cursor.execute("SELECT date_time FROM slots WHERE id = ? AND status = 'free'", (slot_id,))
    slot = cursor.fetchone()
    
    if slot:
        slot_time = slot[0]
        cursor.execute("DELETE FROM slots WHERE id = ?", (slot_id,))
        conn.commit()
        bot.edit_message_text(chat_id=call.message.chat.id, 
                              message_id=call.message.message_id, 
                              text=f"✅ Окошко *{slot_time}* успешно удалено!", 
                              parse_mode="Markdown")
        
        # Обновляем расписание, если нажали из него
        if call.message.text and "Расписание" in call.message.text:
            show_bookings(call.message)
    else:
        bot.send_message(call.message.chat.id, "Окошко не найдено или уже было удалено.")
        
    conn.close()

@bot.message_handler(func=lambda message: message.chat.id in MASTER_IDS and message.text == "➕ Добавить окошко")
def ask_slot_date(message):
    msg = bot.send_message(message.chat.id, "Введите *дату* для новых окошек в формате:\n*ДД.ММ* (например: `25.10`)", parse_mode="Markdown")
    bot.register_next_step_handler(msg, ask_slot_times)

def ask_slot_times(message):
    date_text = message.text.strip()
    
    # Защита от зависания
    if date_text == '/start' or date_text in ["➕ Добавить окошко", "❌ Удалить окошко", "🗓 Свободные окошки", "📋 Посмотреть записи", "❌ Отменить запись"]:
        bot.send_message(message.chat.id, "Добавление отменено. Вы в главном меню 👇", reply_markup=get_master_keyboard())
        if date_text == '/start':
            start_cmd(message)
        return 

    # Проверка формата даты
    if len(date_text) < 4 or '.' not in date_text:
        msg = bot.send_message(message.chat.id, "❌ Неверный формат. Попробуйте еще раз ввести дату (например: `25.10`):", parse_mode="Markdown")
        bot.register_next_step_handler(msg, ask_slot_times)
        return

    msg = bot.send_message(message.chat.id, f"Отлично! Дата: *{date_text}*\n\nТеперь введите все свободные окошки на эту дату *через запятую*:\nНапример: `15:00, 16:00, 17:00, 18:40`", parse_mode="Markdown")
    bot.register_next_step_handler(msg, save_multiple_slots, date_text)

def save_multiple_slots(message, date_text):
    times_text = message.text.strip()
    
    if times_text == '/start' or times_text in ["➕ Добавить окошко", "❌ Удалить окошко", "🗓 Свободные окошки", "📋 Посмотреть записи", "❌ Отменить запись"]:
        bot.send_message(message.chat.id, "Добавление отменено. Вы в главном меню 👇", reply_markup=get_master_keyboard())
        if times_text == '/start':
            start_cmd(message)
        return 

    # Разрезаем текст по запятым и убираем пробелы
    times = [t.strip() for t in times_text.split(',') if t.strip()]
    
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    
    added_slots = []
    duplicate_slots = []
    
    for t in times:
        if ':' not in t:
            continue
            
        slot_text = f"{date_text} {t}"
        try:
            cursor.execute("INSERT INTO slots (date_time) VALUES (?)", (slot_text,))
            added_slots.append(t)
        except sqlite3.IntegrityError:
            duplicate_slots.append(t)
            
    conn.commit()
    conn.close()

    # Собираем отчет
    response = f"📅 *Итоги по дате {date_text}:*\n\n"
    if added_slots:
        response += "✅ Успешно добавлены:\n" + ", ".join(added_slots) + "\n\n"
    if duplicate_slots:
        response += "⚠ Уже были в базе (пропущены):\n" + ", ".join(duplicate_slots) + "\n\n"
    if not added_slots and not duplicate_slots:
        response += "❌ Ничего не добавлено. Проверьте формат времени (например: 15:00, 16:30).\n\n"

    keyboard = types.InlineKeyboardMarkup()
    btn_yes = types.InlineKeyboardButton(text="➕ На другую дату", callback_data="add_more_yes")
    btn_no = types.InlineKeyboardButton(text="🏠 Нет, в меню", callback_data="add_more_no")
    keyboard.add(btn_yes, btn_no)
    
    bot.send_message(message.chat.id, response + "Хотите добавить окошки на другой день?", parse_mode="Markdown", reply_markup=keyboard)

@bot.callback_query_handler(func=lambda call: call.data in ['add_more_yes', 'add_more_no'])
def handle_add_more(call):
    if not admin_allowed(call):
        return
    bot.answer_callback_query(call.id)
    
    if call.data == 'add_more_yes':
        msg = bot.send_message(call.message.chat.id, "Введите *дату* для новых окошек в формате:\n*ДД.ММ* (например: `26.10`):", parse_mode="Markdown")
        bot.register_next_step_handler(msg, ask_slot_times)
    elif call.data == 'add_more_no':
        bot.send_message(call.message.chat.id, "Отлично! Возвращаемся в главное меню 👇", reply_markup=get_master_keyboard())

# КРАСИВОЕ РАСПИСАНИЕ МАСТЕРА
@bot.message_handler(func=lambda message: message.chat.id in MASTER_IDS and message.text == "📋 Посмотреть записи")
def show_bookings(message):
    update_past_slots()
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    
    # Достаем ВСЕ окошки (и пустые, и с заявками, и подтвержденные)
    cursor.execute('''
        SELECT s.id, s.date_time, s.status, b.client_username, b.service 
        FROM slots s 
        LEFT JOIN bookings b ON s.id = b.slot_id 
        WHERE s.status IN ('free', 'pending', 'busy')
    ''')
    rows = cursor.fetchall()
    rows.sort(key=lambda row: slot_sort_key(row[1]))
    conn.close()

    if not rows:
        bot.send_message(message.chat.id, "Расписание пока пустое 🤷‍♀")
        return

    response = "Расписание:\n"
    keyboard = types.InlineKeyboardMarkup()
    buttons = []

    for row in rows:
        slot_id = row[0]
        slot_time = row[1]
        status = row[2]
        username = row[3]
        service = row[4] if row[4] else "Маникюр"
        
        # Убираем смайлики из услуги для строгого расписания
        service_clean = service.replace('💅 ', '').replace('🦶 ', '')

        try:
            now = datetime.now()
            dt_obj = datetime.strptime(f"{slot_time}.{now.year}", "%d.%m %H:%M.%Y")
            if dt_obj.month < now.month and now.month - dt_obj.month > 6:
                dt_obj = dt_obj.replace(year=now.year + 1)
            weekdays = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс']
            months = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек']
            weekday_str = weekdays[dt_obj.weekday()]
            month_str = months[dt_obj.month - 1]
            date_num = dt_obj.strftime("%d").lstrip("0")
            time_str = dt_obj.strftime("%H:%M")
            formatted_date = f"{weekday_str}, {date_num} {month_str} {time_str}"
        except Exception:
            formatted_date = slot_time

        # Собираем строчку и добавляем соответствующую кнопку
        if status == 'free':
            response += f"• {formatted_date} — свободно\n"
            buttons.append(types.InlineKeyboardButton(text=f"🗑 {slot_time}", callback_data=f"delete_{slot_id}"))
        elif status == 'pending':
            tg_link = f"@{username}" if username else "нет тг"
            response += f"• {formatted_date} — {service_clean} (PENDING) — {tg_link}\n"
            buttons.append(types.InlineKeyboardButton(text=f"✅ {slot_time}", callback_data=f"confirm_{slot_id}"))
        elif status == 'busy':
            tg_link = f"@{username}" if username else "нет тг"
            response += f"• {formatted_date} — {service_clean} (CONFIRMED) — {tg_link}\n"
            buttons.append(types.InlineKeyboardButton(text=f"❌ {slot_time}", callback_data=f"cancel_{slot_id}"))
            
    # Выстраиваем кнопки в два столбца для красоты
    for i in range(0, len(buttons), 2):
        if i + 1 < len(buttons):
            keyboard.add(buttons[i], buttons[i+1])
        else:
            keyboard.add(buttons[i])
            
    # Отправляем без Markdown, чтобы @никнеймы с подчеркиванием стали кликабельными ссылками
    bot.send_message(message.chat.id, response, parse_mode=None, reply_markup=keyboard)

@bot.message_handler(func=lambda message: message.chat.id in MASTER_IDS and message.text == "🗓 Свободные окошки")
def show_free_slots(message):
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("SELECT date_time FROM slots WHERE status = 'free'")
    slots = cursor.fetchall()
    slots.sort(key=lambda row: slot_sort_key(row[0]))
    conn.close()

    if not slots:
        bot.send_message(message.chat.id, "У вас пока нет добавленных свободных окошек 🤷‍♀️")
        return

    response = "🗓 *Ваши свободные окошки:*\n\n"
    for slot in slots:
        response += f"🔹 {slot[0]}\n"
    
    bot.send_message(message.chat.id, response, parse_mode="Markdown")

# ================= ИНТЕРФЕЙС КЛИЕНТА =================
def get_client_slots_keyboard():
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("SELECT id, date_time FROM slots WHERE status = 'free'")
    slots = cursor.fetchall()
    slots.sort(key=lambda row: slot_sort_key(row[1]))
    conn.close()

    keyboard = types.InlineKeyboardMarkup()
    if not slots:
        return None

    for slot_id, date_time in slots:
        keyboard.add(types.InlineKeyboardButton(text=date_time, callback_data=f"book_{slot_id}"))
    return keyboard

def get_client_keyboard():
    keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True)
    keyboard.add(types.KeyboardButton("🗓 Записаться"), types.KeyboardButton("💅 Мои записи"))
    return keyboard

@bot.message_handler(func=lambda message: message.text == "🗓 Записаться" and message.chat.id not in MASTER_IDS)
def show_client_slots_menu(message):
    update_past_slots()
    
    kb = get_client_slots_keyboard()
    if kb:
        bot.send_message(message.chat.id, "Выбери удобное свободное окошко ниже:", reply_markup=kb)
    else:
        bot.send_message(message.chat.id, "К сожалению, сейчас нет свободных окошек для записи. Загляните чуть позже!")

@bot.message_handler(func=lambda message: message.text == "💅 Мои записи" and message.chat.id not in MASTER_IDS)
def show_client_history(message):
    update_past_slots()
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    # Достаем еще и id окошка (s.id), чтобы знать, что именно отменять
    cursor.execute('''
        SELECT s.id, s.date_time, s.status, b.service 
        FROM slots s JOIN bookings b ON s.id = b.slot_id
        WHERE b.client_chat_id = ?
    ''', (message.chat.id,))
    records = cursor.fetchall()
    records.sort(key=lambda row: slot_sort_key(row[1]))
    conn.close()

    if not records:
        bot.send_message(message.chat.id, "У вас пока нет записей 🤷‍♀️")
        return

    history = ""
    active_slots = []
    
    for row in records:
        slot_id = row[0]
        date_time = row[1]
        status = row[2]
        service = row[3] if row[3] else "💅 Маникюр"
        
        if status in ['busy', 'pending']:
            active_slots.append((slot_id, date_time, service, status))
        elif status == 'completed':
            history += f"{date_time} ({service})\n"
            
    # Если есть активные записи, выводим каждую отдельным сообщением с кнопкой отмены
    if active_slots:
        bot.send_message(message.chat.id, "💅 *Ваши предстоящие записи:*", parse_mode="Markdown")
        for slot_id, date_time, service, status in active_slots:
            status_mark = "⏳ (Ожидает подтверждения)" if status == 'pending' else "✅ (Подтверждена)"
            
            keyboard = types.InlineKeyboardMarkup()
            keyboard.add(types.InlineKeyboardButton(text="❌ Отменить запись", callback_data=f"clientcancel_{slot_id}"))
            
            bot.send_message(message.chat.id, f"*{date_time}* — {service}\nСтатус: {status_mark}", parse_mode="Markdown", reply_markup=keyboard)

    # Выводим историю прошедших визитов одним текстом, если она есть
    if history:
        bot.send_message(message.chat.id, f"📖 *История визитов:*\n{history}", parse_mode="Markdown")

# --- ОТМЕНА ЗАПИСИ САМОЙ КЛИЕНТКОЙ ---
@bot.callback_query_handler(func=lambda call: call.data.startswith('clientcancel_'))
def handle_client_cancel(call):
    slot_id = call.data.split('_')[1]
    bot.answer_callback_query(call.id)
    
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    
    # Ищем эту запись и проверяем, что она принадлежит именно этому пользователю
    cursor.execute('''
        SELECT s.date_time, b.client_name, b.client_username, b.service 
        FROM slots s JOIN bookings b ON s.id = b.slot_id 
        WHERE s.id = ? AND b.client_chat_id = ?
    ''', (slot_id, call.message.chat.id))
    info = cursor.fetchone()
    
    if info:
        slot_time, client_name, client_username, service_name = info[0], info[1], info[2], info[3]
        safe_username = client_username.replace('_', '\\_') if client_username else "нет тг"
        
        # Удаляем бронь из базы и освобождаем окошко
        cursor.execute("DELETE FROM bookings WHERE slot_id = ?", (slot_id,))
        cursor.execute("UPDATE slots SET status = 'free' WHERE id = ?", (slot_id,))
        conn.commit()
        
        # Меняем сообщение у клиентки (кнопка отмены пропадает)
        bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, 
                              text=f"❌ Ваша запись на *{slot_time}* ({service_name}) успешно отменена.", parse_mode="Markdown")
        
        # Отправляем громкое уведомление мастеру
        master_msg = (
            "⚠️ *Внимание! Клиент отменил запись!*\n\n"
            f"👤 Клиент: {client_name} (@{safe_username})\n"
            f"✨ Услуга: {service_name}\n"
            f"📅 Время: {slot_time}\n\n"
            "Окошко снова стало свободным и доступно для других клиенток."
        )
        notify_admins(master_msg, parse_mode="Markdown")
    else:
        bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, text="Запись не найдена. Возможно, она уже была отменена.")
        
    conn.close()

@bot.message_handler(commands=['start'])
def start_cmd(message):
    if message.chat.id in MASTER_IDS:
        bot.send_message(message.chat.id, "Привет, самая лучшая любимая дорогая девушка в мире!❤️❤️❤️\nя твой бот-раб))). Рад тебя видеть. Управляй окошками через меню 👇", reply_markup=get_master_keyboard())
    else:
        kb = get_client_slots_keyboard()
        bot.send_message(message.chat.id, "Привет! ✨ Добро пожаловать на запись к мастеру маникюра.", reply_markup=get_client_keyboard())
        
        if kb:
            bot.send_message(message.chat.id, "Выбери удобное свободное окошко ниже:", reply_markup=kb)
        else:
            bot.send_message(message.chat.id, "К сожалению, сейчас нет свободных окошек для записи. Загляните чуть позже!")

# Обработка выбора окошка клиентом
@bot.callback_query_handler(func=lambda call: call.data.startswith('book_'))
def handle_booking(call):
    slot_id = call.data.split('_')[1]
    bot.answer_callback_query(call.id)

    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("SELECT date_time, status FROM slots WHERE id = ?", (slot_id,))
    slot = cursor.fetchone()
    conn.close()

    if not slot or slot[1] != 'free':
        bot.send_message(call.message.chat.id, "Извините, это окошко уже заняли или удалили 😔 Пожалуйста, выберите другое.")
        return

    keyboard = types.InlineKeyboardMarkup()
    btn_man = types.InlineKeyboardButton(text="💅 Маникюр", callback_data=f"srv_man_{slot_id}")
    btn_ped = types.InlineKeyboardButton(text="🦶 Педикюр", callback_data=f"srv_ped_{slot_id}")
    keyboard.add(btn_man)
    keyboard.add(btn_ped)

    bot.edit_message_text(chat_id=call.message.chat.id, 
                          message_id=call.message.message_id, 
                          text=f"Вы выбрали время: *{slot[0]}*\n\n✨ Выберите услугу:", 
                          reply_markup=keyboard, parse_mode="Markdown")

# Ловим выбор услуги
@bot.callback_query_handler(func=lambda call: call.data.startswith('srv_'))
def handle_service(call):
    parts = call.data.split('_')
    srv_type = parts[1]
    slot_id = parts[2]
    
    service_name = "💅 Маникюр" if srv_type == 'man' else "🦶 Педикюр"
    bot.answer_callback_query(call.id)
    
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("SELECT date_time FROM slots WHERE id = ?", (slot_id,))
    slot = cursor.fetchone()
    
    cursor.execute("SELECT client_name FROM bookings WHERE client_chat_id = ? ORDER BY id DESC LIMIT 1", (call.message.chat.id,))
    known_client = cursor.fetchone()
    conn.close()
    
    if not slot:
        return
        
    slot_time = slot[0]
    
    bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, 
                          text=f"Вы выбрали: *{slot_time}*\nУслуга: {service_name}", parse_mode="Markdown")

    if known_client:
        client_name = known_client[0]
        client_username = call.from_user.username or "нет"
        execute_booking(call.message.chat.id, slot_id, slot_time, client_name, client_username, service_name)
    else:
        msg = bot.send_message(call.message.chat.id, "Напишите, пожалуйста, ваше *Имя* для связи:", parse_mode="Markdown")
        bot.register_next_step_handler(msg, finalize_booking, slot_id, slot_time, service_name)

def finalize_booking(message, slot_id, slot_time, service_name):
    client_name = message.text
    client_username = message.from_user.username or "нет"
    execute_booking(message.chat.id, slot_id, slot_time, client_name, client_username, service_name)

def execute_booking(chat_id, slot_id, slot_time, client_name, client_username, service_name):
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    
    # Статус PENDING
    cursor.execute("UPDATE slots SET status = 'pending' WHERE id = ?", (slot_id,))
    cursor.execute("INSERT INTO bookings (slot_id, client_name, client_phone, client_username, client_chat_id, service) VALUES (?, ?, ?, ?, ?, ?)", 
                   (slot_id, client_name, "", client_username, chat_id, service_name))
    conn.commit()
    conn.close()

    safe_username = client_username.replace('_', '\\_')

    try:
        now = datetime.now()
        dt_obj = datetime.strptime(f"{slot_time}.{now.year}", "%d.%m %H:%M.%Y")
        if dt_obj.month < now.month and now.month - dt_obj.month > 6:
            dt_obj = dt_obj.replace(year=now.year + 1)
        
        weekdays = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс']
        months = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек']
        
        weekday_str = weekdays[dt_obj.weekday()]
        month_str = months[dt_obj.month - 1]
        date_num = dt_obj.strftime("%d").lstrip("0")
        time_str = dt_obj.strftime("%H:%M")
    except Exception:
        date_parts = slot_time.split(' ')
        date_str = date_parts[0] if len(date_parts) > 0 else slot_time
        time_str = date_parts[1] if len(date_parts) > 1 else ""
        weekday_str, month_str, date_num = "", "", date_str

    bot.send_message(chat_id, f"⏳ Ваша заявка на *{slot_time}* отправлена мастеру!\n\nОжидайте подтверждения...", parse_mode="Markdown")

    notification = (
        "🆕 *Новая заявка*\n"
        f"Клиент: @{safe_username}\n"
        f"Дата: {weekday_str}, {date_num} {month_str}\n"
        f"Время: {time_str}\n"
        f"Услуга: {service_name}\n"
        "Статус: PENDING"
    )
    
    keyboard = types.InlineKeyboardMarkup()
    btn_confirm = types.InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"confirm_{slot_id}")
    btn_reject = types.InlineKeyboardButton(text="⛔️ Не подтвердить", callback_data=f"reject_{slot_id}")
    keyboard.add(btn_confirm, btn_reject)

    notify_admins(notification, parse_mode="Markdown", reply_markup=keyboard)

# --- ОБРАБОТКА ЗАЯВОК МАСТЕРОМ ---
@bot.callback_query_handler(func=lambda call: call.data.startswith('confirm_'))
def handle_confirm(call):
    if not admin_allowed(call):
        return
    slot_id = call.data.split('_')[1]
    
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("BEGIN IMMEDIATE")
    cursor.execute("UPDATE slots SET status = 'busy' WHERE id = ? AND status = 'pending'", (slot_id,))
    if cursor.rowcount == 0:
        conn.close()
        bot.answer_callback_query(call.id, "Заявка уже обработана", show_alert=True)
        return
    conn.commit()
    bot.answer_callback_query(call.id, "Запись подтверждена!")
    
    cursor.execute("SELECT client_chat_id, s.date_time, b.service FROM bookings b JOIN slots s ON b.slot_id = s.id WHERE slot_id = ?", (slot_id,))
    info = cursor.fetchone()
    conn.close()

    slot_time_display = info[1] if info else "неизвестно"
    
    # Определяем, откуда нажали кнопку
    if call.message.text and "Статус: PENDING" in call.message.text:
        new_text = call.message.text.replace("Статус: PENDING", "Статус: ✅ CONFIRMED")
        try: bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, text=new_text, parse_mode=None)
        except Exception: pass
    elif call.message.text and "Расписание" in call.message.text:
        bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, text=f"✅ Запись на {slot_time_display} подтверждена!")
        show_bookings(call.message) # Сразу обновляем расписание
        
    if info:
        client_chat_id, slot_time, service_name = info[0], info[1], info[2]
        try:
            now = datetime.now()
            dt_obj = datetime.strptime(f"{slot_time}.{now.year}", "%d.%m %H:%M.%Y")
            if dt_obj.month < now.month and now.month - dt_obj.month > 6: dt_obj = dt_obj.replace(year=now.year + 1)
            weekdays = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс']
            weekday_str = weekdays[dt_obj.weekday()]
            date_str = dt_obj.strftime("%d.%m")
            time_str = dt_obj.strftime("%H:%M")
        except Exception:
            date_parts = slot_time.split(' ')
            date_str = date_parts[0] if len(date_parts) > 0 else slot_time
            time_str = date_parts[1] if len(date_parts) > 1 else ""
            weekday_str = ""

        client_msg = (
            "✅ Ваша запись подтверждена!\n\n"
            "👤 Мастер: @hiroko\\_ine\n"
            f"✨ Услуга: {service_name}\n"
            f"📅 Дата: {weekday_str} ({date_str})\n"
            f"🕐 Время: {time_str}\n\n"
            "Пожалуйста не опаздывайте💞"
        )
        try: bot.send_message(client_chat_id, client_msg, parse_mode="Markdown")
        except Exception: pass

@bot.callback_query_handler(func=lambda call: call.data.startswith('reject_'))
def handle_reject(call):
    if not admin_allowed(call):
        return
    slot_id = call.data.split('_')[1]
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("BEGIN IMMEDIATE")
    cursor.execute("SELECT client_chat_id, s.date_time, b.service FROM bookings b JOIN slots s ON b.slot_id = s.id WHERE slot_id = ? AND s.status = 'pending'", (slot_id,))
    info = cursor.fetchone()
    
    if not info:
        conn.close()
        bot.answer_callback_query(call.id, "Заявка уже обработана", show_alert=True)
        return
    if info:
        client_chat_id, slot_time, service_name = info[0], info[1], info[2]
        cursor.execute("DELETE FROM bookings WHERE slot_id = ?", (slot_id,))
        cursor.execute("UPDATE slots SET status = 'free' WHERE id = ?", (slot_id,))
        conn.commit()
        bot.answer_callback_query(call.id, "Запись отклонена!")
        new_text = call.message.text.replace("Статус: PENDING", "Статус: ❌ REJECTED")
        bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, text=new_text, parse_mode=None)
        
        try:
            now = datetime.now()
            dt_obj = datetime.strptime(f"{slot_time}.{now.year}", "%d.%m %H:%M.%Y")
            if dt_obj.month < now.month and now.month - dt_obj.month > 6: dt_obj = dt_obj.replace(year=now.year + 1)
            weekdays = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс']
            weekday_str = weekdays[dt_obj.weekday()]
            date_str = dt_obj.strftime("%d.%m")
            time_str = dt_obj.strftime("%H:%M")
        except Exception:
            date_parts = slot_time.split(' ')
            date_str = date_parts[0] if len(date_parts) > 0 else slot_time
            time_str = date_parts[1] if len(date_parts) > 1 else ""
            weekday_str = ""

        client_msg = (
            "❌ Ваша запись отменена\n\n"
            "👤 Мастер: @hiroko\\_ine\n"
            f"✨ Услуга: {service_name}\n"
            f"📅 Дата: {weekday_str} ({date_str})\n"
            f"🕐 Время: {time_str}"
        )
        try: bot.send_message(client_chat_id, client_msg, parse_mode="Markdown")
        except Exception: pass
    conn.close()

# 1. Показываем список занятых окошек (с именами клиенток)
@bot.message_handler(func=lambda message: message.chat.id in MASTER_IDS and message.text == "❌ Отменить запись")
def show_busy_slots_for_cancel(message):
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute('''
        SELECT s.id, s.date_time, b.client_name 
        FROM slots s
        JOIN bookings b ON s.id = b.slot_id
        WHERE s.status IN ('busy', 'pending')
    ''')
    busy_slots = cursor.fetchall()
    busy_slots.sort(key=lambda row: slot_sort_key(row[1]))
    conn.close()

    if not busy_slots:
        bot.send_message(message.chat.id, "У вас нет активных записей или заявок для отмены 🤷‍♀️")
        return

    keyboard = types.InlineKeyboardMarkup()
    for slot_id, date_time, client_name in busy_slots:
        keyboard.add(types.InlineKeyboardButton(
            text=f"🚫 {date_time} - {client_name}", 
            callback_data=f"cancel_{slot_id}"
        ))
    
    bot.send_message(message.chat.id, "Выберите запись, которую хотите отменить:\n*(Окошко снова станет свободным для других)*", reply_markup=keyboard)

#  Обрабатываем нажатие на кнопку отмены
@bot.callback_query_handler(func=lambda call: call.data.startswith('cancel_'))
def handle_cancel_booking(call):
    if not admin_allowed(call):
        return
    slot_id = call.data.split('_')[1]
    bot.answer_callback_query(call.id)

    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    cursor.execute("BEGIN IMMEDIATE")
    cursor.execute('''
        SELECT s.date_time, b.client_name, b.client_chat_id, b.service
        FROM slots s JOIN bookings b ON s.id = b.slot_id WHERE s.id = ? AND s.status IN ('busy', 'pending')
    ''', (slot_id,))
    info = cursor.fetchone()
    
    if info:
        slot_time, client_name, client_chat_id, service_name = info[0], info[1], info[2], info[3]
        
        cursor.execute("DELETE FROM bookings WHERE slot_id = ?", (slot_id,))
        cursor.execute("UPDATE slots SET status = 'free' WHERE id = ?", (slot_id,))
        conn.commit()
        
        try:
            now = datetime.now()
            dt_obj = datetime.strptime(f"{slot_time}.{now.year}", "%d.%m %H:%M.%Y")
            if dt_obj.month < now.month and now.month - dt_obj.month > 6: dt_obj = dt_obj.replace(year=now.year + 1)
            weekdays = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс']
            weekday_str = weekdays[dt_obj.weekday()]
            date_str = dt_obj.strftime("%d.%m")
            time_str = dt_obj.strftime("%H:%M")
        except Exception:
            date_parts = slot_time.split(' ')
            date_str = date_parts[0] if len(date_parts) > 0 else slot_time
            time_str = date_parts[1] if len(date_parts) > 1 else ""
            weekday_str = ""

        if client_chat_id:
            client_msg = (
                "❌ *Ваша запись отменена*\n\n"
                "👤 Мастер: @hiroko\\_ine\n"
                f"✨ Услуга: {service_name}\n"
                f"📅 Дата: {weekday_str} ({date_str})\n"
                f"🕐 Время: {time_str}"
            )
            try: bot.send_message(client_chat_id, client_msg, parse_mode="Markdown")
            except Exception: pass
        
        bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id, 
                              text=f"✅ Запись клиента *{client_name}* на *{slot_time}* успешно отменена!\nУведомление клиентке отправлено.", 
                              parse_mode="Markdown")
                              
        # Обновляем расписание, если нажали из него
        if call.message.text and "Расписание" in call.message.text:
            show_bookings(call.message)
    else:
        bot.send_message(call.message.chat.id, "Запись не найдена. Возможно, она уже была отменена.")
    conn.close()

# ================= АВТОМАТИЧЕСКИЕ НАПОМИНАНИЯ =================
def send_daily_reminders():
    """Находит все подтвержденные записи на завтра и рассылает уведомления"""
    # Вычисляем завтрашнюю дату
    tomorrow = datetime.now() + timedelta(days=1)
    tomorrow_str = tomorrow.strftime("%d.%m") # Получаем строку вида "29.06"
    
    conn = sqlite3.connect('barbershop.db')
    cursor = conn.cursor()
    # Ищем только подтвержденные записи (status = 'busy') на завтрашнее число
    cursor.execute('''
        SELECT b.client_chat_id, s.date_time, b.service 
        FROM bookings b 
        JOIN slots s ON b.slot_id = s.id 
        WHERE s.status = 'busy' AND s.date_time LIKE ?
    ''', (f"{tomorrow_str}%",))
    reminders = cursor.fetchall()
    conn.close()
    
    for chat_id, slot_time, service in reminders:
        try:
            # Извлекаем чистое время из строки "29.06 16:10" -> "16:10"
            time_str = slot_time.split(' ')[1] if ' ' in slot_time else slot_time
            
            reminder_msg = (
                "🔔 *Напоминание о записи!*\n\n"
                "Завтра вы записаны к мастеру: @hiroko\\_ine\n"
                f"✨ Услуга: {service}\n"
                f"🕐 Время: {time_str}\n\n"
                "Пожалуйста, не опаздывайте💞"
            )
            bot.send_message(chat_id, reminder_msg, parse_mode="Markdown")
        except Exception:
            # Если клиентка заблокировала бота, просто пропускаем её, чтобы код не упал
            pass

def reminder_scheduler():
    """Фоновый таймер, который проверяет время и запускает рассылку в 18:00"""
    while True:
        now = datetime.now()
        # Если на часах ровно 18:00
        if now.hour == 18 and now.minute == 0:
            send_daily_reminders()
            time.sleep(61)
        time.sleep(30) # Проверяем время каждые 30 секунд

if __name__ == '__main__':

    threading.Thread(target=reminder_scheduler, daemon=True).start()

    print("Бот маникюра успешно запущен...")
    bot.infinity_polling()