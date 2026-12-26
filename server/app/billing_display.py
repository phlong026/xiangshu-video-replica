"""账务展示只认可以唯一定位到任务的操作。"""

# 这两组任务共用服务名，账本没有记录来源表。即使同一用户同号也不能猜归属。
UNAMBIGUOUS_OPERATION_SQL = """
    NOT (op.service = 'analysis' AND EXISTS (
        SELECT 1 FROM replica_prompt_tasks prompt
        WHERE prompt.id = op.source_id AND prompt.created_by_user_id = op.user_id
    ))
    AND NOT (op.service = 'character' AND EXISTS (
        SELECT 1 FROM character_sheet_tasks sheet
        JOIN character_generation_tasks view_task ON view_task.id = sheet.id
        WHERE sheet.id = op.source_id AND sheet.created_by_user_id = op.user_id
          AND (view_task.created_by = op.user_id OR view_task.created_by IS NULL)
    ))
"""
