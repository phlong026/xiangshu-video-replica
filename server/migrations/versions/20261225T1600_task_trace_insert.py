"""避免首次登记任务编号时在空表计划下反复全表扫描。"""

from alembic import op

revision = "20261225T1600_task_trace_insert"
down_revision = "20261225T1500_task_wallet_activity"
branch_labels = None
depends_on = None


def _install(*, fast: bool) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # 主键冲突后的检查已覆盖重复登记。没有父任务时也无需查表，行类型提供空字段。
    parent_type = "task_diagnostic_refs%ROWTYPE" if fast else "record"
    check = (
        ""
        if fast
        else """IF EXISTS(SELECT 1 FROM task_diagnostic_refs WHERE task_type=kind AND task_id=task)
            THEN RETURN; END IF;
          """
    )
    parent = """SELECT * INTO parent_ref FROM task_diagnostic_refs
            WHERE task_type=kind AND task_id=parent_id;"""
    if fast:
        parent = f"IF parent_id IS NOT NULL THEN {parent} END IF;"
    op.execute(f"""CREATE OR REPLACE FUNCTION register_task_diagnostic_ref(
        kind text, task text, payload jsonb)
        RETURNS void LANGUAGE plpgsql AS $$
        DECLARE candidate text; collision integer := 0; parent_ref {parent_type};
                enqueue_ref text; parent_id text; root_id text; correlation text;
        BEGIN
          {check}enqueue_ref := NULLIF(current_setting('app.request_id',true),'');
          parent_id := NULLIF(payload->>'retry_of_task_id','');
          {parent}
          root_id := COALESCE(parent_ref.root_task_id, task);
          correlation := COALESCE(parent_ref.request_id, enqueue_ref,
                                  'task_' || kind || '_' || task);
          LOOP
            candidate := upper(substr(md5(kind || ':' || task || ':' || collision::text),1,8));
            INSERT INTO task_diagnostic_refs(task_type,task_id,short_ref,request_id,
              enqueue_request_id,parent_task_id,root_task_id,batch_id)
            VALUES(kind,task,candidate,correlation,enqueue_ref,parent_id,root_id,payload->>'batch_id')
            ON CONFLICT DO NOTHING;
            IF FOUND OR EXISTS(SELECT 1 FROM task_diagnostic_refs
                              WHERE task_type=kind AND task_id=task) THEN RETURN; END IF;
            collision := collision + 1;
            IF collision > 4096 THEN
              RAISE EXCEPTION 'diagnostic reference capacity exhausted';
            END IF;
          END LOOP;
        END $$""")


def upgrade() -> None:
    _install(fast=True)


def downgrade() -> None:
    _install(fast=False)
