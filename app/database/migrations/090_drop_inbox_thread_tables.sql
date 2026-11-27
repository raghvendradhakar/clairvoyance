-- 090: conversations — drop the inbox thread tables.
-- Owner: conversations.
--
-- 087 created crm_conversation_session and crm_conversation_message for an
-- inbox that kept its own threads. The inbox now keeps a WhatsApp chat in
-- Buddy's chat tables (chat_session / chat_message), so these two tables go,
-- with any rows in them. No code on release reads or writes them; the pull
-- requests that did were closed without merging.
--
-- Kept from 087: chat_session.channel and the widened
-- chat_session_ended_reason_check. WhatsApp chats use both.
--
-- scripts/check_crm_boundaries.py keeps both names in TABLE_OWNERS, because
-- rule 6 still reads 087's CREATE TABLE.

-- The timeline first: it holds the foreign key to the thread.
DROP TABLE IF EXISTS crm_conversation_message;
DROP TABLE IF EXISTS crm_conversation_session;
