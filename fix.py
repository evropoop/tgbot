import pathlib
import py_compile
import subprocess
import sys


def apply_patch(content: str) -> str:
    # 1. Замена @username на @miroslavskayaboks в 19-м вопросе и подсказках
    updated = (
        content
        .replace("или ваш @username", "или ваш @miroslavskayaboks")
        .replace("телефона / @username", "телефона / @miroslavskayaboks")
    )

    # 2. Обработка голосовых (ГС), аудио и кружков в вопросах со свободным вводом текста
    marker_voice = "Голосовые сообщения здесь не принимаются"
    if marker_voice not in updated:
        # 2a. В шаге 19 (контакт)
        old_q19_branch = (
            "        if message.contact and message.contact.phone_number:\n"
        )
        new_q19_branch = (
            "        if message.voice or message.audio or message.video_note:\n"
            "            await message.answer(\n"
            "                \"🎙 Голосовые сообщения здесь не принимаются — пожалуйста, напишите ваш контакт текстом \"\n"
            "                \"(номер телефона или @miroslavskayaboks) либо нажмите кнопку «📱 Поделиться контактом» 👇\"\n"
            "            )\n"
            "            return\n"
            "        if message.contact and message.contact.phone_number:\n"
        )
        if old_q19_branch in updated:
            updated = updated.replace(old_q19_branch, new_q19_branch, 1)

        # 2b. В остальных вопросах, где нужно написать свой вариант (10, 11, 13.1, 14, 16, 17, 18)
        old_text_check = (
            "    # Остальные текстовые вопросы требуют текстового сообщения\n"
            "    if not message.text or not message.text.strip():\n"
            "        await message.answer(\"Пожалуйста, напишите ответ текстом:\")\n"
            "        return\n"
        )
        new_text_check = (
            "    # Если в вопросе со свободным ответом прислали голосовое / аудио / кружок\n"
            "    if message.voice or message.audio or message.video_note:\n"
            "        await message.answer(\n"
            "            \"🎙 Голосовые сообщения здесь не принимаются — пожалуйста, напишите ваш ответ текстом ✍️\"\n"
            "        )\n"
            "        return\n\n"
            "    # Остальные текстовые вопросы требуют текстового сообщения\n"
            "    if not message.text or not message.text.strip():\n"
            "        await message.answer(\"Пожалуйста, напишите ответ текстом:\")\n"
            "        return\n"
        )
        if old_text_check in updated:
            updated = updated.replace(old_text_check, new_text_check, 1)

    return updated


def main():
    target = pathlib.Path("tgbot.py")
    if not target.exists():
        print("[ОШИБКА] Файл tgbot.py не найден в текущей папке!")
        sys.exit(1)

    content = target.read_text(encoding="utf-8")
    updated = apply_patch(content)

    if updated != content:
        target.write_text(updated, encoding="utf-8")
        py_compile.compile(str(target), doraise=True)
        print("[1/2] Файл tgbot.py успешно обновлён (добавлена просьба написать текстом при отправке ГС).")
    else:
        print("[1/2] Все изменения в tgbot.py уже применены.")

    print("[2/2] Отправка изменений в GitHub...")
    subprocess.run(["git", "add", "tgbot.py"], check=False)
    subprocess.run(["git", "commit", "-m", "Ask user to type text when voice message sent in text steps"], check=False)
    subprocess.run(["git", "push"], check=False)
    print("Готово!")


if __name__ == "__main__":
    main()
