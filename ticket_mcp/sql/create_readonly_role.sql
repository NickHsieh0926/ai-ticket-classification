-- MCP server 專用的唯讀角色：最小權限
CREATE ROLE mcp_reader LOGIN PASSWORD :'mcp_password';

GRANT CONNECT ON DATABASE ai_ticket TO mcp_reader;
GRANT USAGE ON SCHEMA public TO mcp_reader;

-- 只開放工具需要的兩張表。
GRANT SELECT ON tickets, ticket_embeddings TO mcp_reader;

-- 第二層保護：角色開的交易預設也是唯讀
ALTER ROLE mcp_reader SET default_transaction_read_only = on;

-- 第三層保護：任何查詢超過 5 秒就中止，避免一個慢查詢拖住資料庫
ALTER ROLE mcp_reader SET statement_timeout = '5s';