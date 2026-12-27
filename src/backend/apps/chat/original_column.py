"""Bridge web and worker rollouts until the separately approved column rename."""


def original_column(cursor):
    # Resolve per operation so a long-lived worker also sees a migration or rollback.
    cursor.execute("""
        SELECT attname FROM pg_attribute
        WHERE attrelid='knowledge.document_version'::regclass
          AND attname IN ('original_docx','original_file') AND attnum>0 AND NOT attisdropped
    """)
    names = [row[0] for row in cursor.fetchall()]
    if names == ["original_file"]:
        return "original_file"
    if names == ["original_docx"]:
        return "original_docx"
    raise RuntimeError("Expected exactly one original file column in knowledge.document_version")
