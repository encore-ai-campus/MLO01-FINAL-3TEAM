-- Run as the owner of the Notion intake relations after #450.
GRANT SELECT ON voc.notion_gmail_thread TO :"gmail_role";
GRANT SELECT, INSERT, UPDATE ON voc.notion_form_contact TO :"notion_role";
