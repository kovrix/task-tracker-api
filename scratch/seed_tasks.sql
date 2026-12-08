-- Тестові дані для перевірки міграції owner_id на непорожній таблиці
INSERT INTO tasks (title, description, done) VALUES
    ('Купити хліб', NULL, false),
    ('Написати звіт', 'до п''ятниці', false),
    ('Зателефонувати лікарю', NULL, true),
    ('Оплатити інтернет', NULL, false);
