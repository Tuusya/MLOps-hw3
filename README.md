
## Как запустить

1. Создайте локальный `.env` из шаблона и проверьте входные данные:
  
   make env
   
   make validate

3. Поднимите контейнеры и загрузите данные + векторный индекс:

   make up
   
   make seed

5. Проверьте готовность сервиса:
 
   curl -s http://localhost:8000/health
  


## Примеры работы через CLI

Вопрос по документации и фактическому тарифу

docker compose exec agent python -m app.cli chat s1 "Проверь фактический тариф. Можно ли загрузить файл 1200 МиБ?"

Сохранение памяти и проверка в новом диалоге

docker compose exec agent python -m app.cli remember client_os "инструкции для Linux"

docker compose exec agent python -m app.cli chat s2 "Для какой ОС я просил инструкции?"

## Автотесты без внешнего API 

Установите в `.env` режим `LLM_MODE=mock` тесты проходят локально без ключей и GPU:

make test

Проверяются 6 сценариев:
* изоляция доступа к обращениям (пользователь vs оператор);
* долговременная память между диалогами, изоляция между пользователями и защита от `stale_vector_memory`;
* двухэтапное подтверждение тикета и отклонение устаревшего черновика;
* восстановление после потери ответа на запись (`lost_write_response_once`, `502` → повтор с тем же `Idempotency-Key` → `200`, без дубля);
* фильтрация prompt injection (`imported_note`) с фиксацией в трассе;
* переиндексация с исключением устаревшей версии документа.


## Оценка (`baseline` vs `candidate`) 

Для прогонов с настоящей моделью задайте в `.env` параметры `LLM_MODE=openai`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` и перед сменой конфигурации пересоздавайте контейнер `agent`:

1. Оценка baseline-v1 (в .env: AGENT_CONFIG=configs/baseline.yaml)

docker compose up -d --force-recreate agent

make eval CONFIG=baseline

2. Оценка candidate-v1 (в .env: AGENT_CONFIG=configs/candidate.yaml)
   
docker compose up -d --force-recreate agent

make eval CONFIG=candidate

3. Нагрузочный тест на принятой версии (параллелизм 1 и 4)

make load CONFIG=candidate CONCURRENCY=1

make load CONFIG=candidate CONCURRENCY=4


Результаты сохраняются в `results/`. 
