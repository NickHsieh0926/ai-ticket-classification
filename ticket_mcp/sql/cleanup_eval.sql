BEGIN;
DELETE FROM ticket_embeddings
WHERE content IN (
    'I was charged twice for my subscription this month.',
    'The app crashes when I upload a file',
    'My invoice shows the wrong address'
)
RETURNING id, content, created_at;
COMMIT;