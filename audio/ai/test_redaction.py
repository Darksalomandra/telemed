"""Все персональные данные в примерах вымышлены."""

import unittest

from audio.ai.redaction import redact


class RedactionTest(unittest.TestCase):
    def test_names_and_keep_context(self) -> None:
        result = redact("Меня зовут Иван Иванович Тестов. Сегодня хорошая погода.")
        self.assertIn("[ФИО]", result)
        self.assertNotIn("Иван", result)
        self.assertNotIn("Тестов", result)
        self.assertIn("Сегодня хорошая погода.", result)

    def test_natasha_recognizes_person_without_intro(self) -> None:
        result = redact("С нами встретилась Анна Петрова вчера утром.")
        self.assertIn("[ФИО]", result)
        self.assertNotIn("Петрова", result)

    def test_email_phone_and_document_variants(self) -> None:
        result = redact(
            "Почта demo@example.test, телефон +7 (000) 123-45-67. "
            "Паспорт 00 01 000002, СНИЛС 000-001-002 03."
        )
        self.assertEqual(result.count("[ДОКУМЕНТ]"), 2)
        self.assertIn("[EMAIL]", result)
        self.assertIn("[ТЕЛЕФОН]", result)
        self.assertNotIn("example", result)
        self.assertNotIn("123-45", result)
        self.assertNotIn("000002", result)
        self.assertNotIn("001-002", result)

    def test_address_with_house_and_flat(self) -> None:
        result = redact("Мой адрес: город Примерск, улица Учебная, дом 2, квартира 3.")
        self.assertEqual(result, "Мой адрес: [АДРЕС].")

    def test_spoken_email_and_neutral_phrase(self) -> None:
        self.assertEqual(redact("связь через демо собака пример точка ру"), "связь через [EMAIL]")
        self.assertEqual(redact("Температура двадцать два градуса."), "Температура двадцать два градуса.")


if __name__ == "__main__":
    unittest.main()
