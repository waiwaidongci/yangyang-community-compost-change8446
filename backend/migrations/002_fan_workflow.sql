-- 堆肥棚风机开机派单、回执与班次交班。
-- 规则来源：疑似变点可先派单开风机；同棚有未回执单不再派、重试不重复出单；
-- 回执记实际开停槽位或未执行；封班后停发当班开机单；未回执单由接班人照单跟进；
-- 晚到处置记录齐了再重算定案，交班结果永久保留当初派单缘由与实做情况。

CREATE TABLE shift_handovers (
    id uuid PRIMARY KEY,
    shed text NOT NULL CHECK (char_length(shed) BETWEEN 1 AND 64),
    shift_code text NOT NULL DEFAULT 'default'
        CHECK (char_length(shift_code) BETWEEN 1 AND 64),
    status text NOT NULL CHECK (status IN ('sealed','finalized')),
    seal_note text CHECK (seal_note IS NULL OR char_length(seal_note) <= 600),
    sealed_by uuid REFERENCES users(id),
    sealed_at timestamptz NOT NULL DEFAULT now(),
    progress_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(progress_snapshot) = 'object'),
    final_report jsonb CHECK (final_report IS NULL OR jsonb_typeof(final_report) = 'object'),
    finalized_by uuid REFERENCES users(id),
    finalized_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shed, shift_code),
    CHECK ((status = 'finalized') = (final_report IS NOT NULL AND finalized_at IS NOT NULL))
);

CREATE TABLE fan_orders (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE,
    shed text NOT NULL CHECK (char_length(shed) BETWEEN 1 AND 64),
    shift_code text NOT NULL DEFAULT 'default'
        CHECK (char_length(shift_code) BETWEEN 1 AND 64),
    dataset_id uuid REFERENCES datasets(id),
    run_id uuid REFERENCES runs(id),
    candidate_slot integer CHECK (candidate_slot IS NULL OR candidate_slot BETWEEN 1 AND 99999),
    trigger_source text NOT NULL DEFAULT 'candidate'
        CHECK (trigger_source IN ('candidate','confirmed','manual')),
    reason text NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 800),
    status text NOT NULL DEFAULT 'dispatched'
        CHECK (status IN ('dispatched','executed','not_executed')),
    request_key text,
    created_by uuid NOT NULL REFERENCES users(id),
    dispatched_at timestamptz NOT NULL DEFAULT now(),
    receipted_at timestamptz,
    receipt_by uuid REFERENCES users(id),
    start_slot integer CHECK (start_slot IS NULL OR start_slot BETWEEN 1 AND 99999),
    stop_slot integer CHECK (stop_slot IS NULL OR stop_slot BETWEEN 1 AND 99999),
    receipt_note text CHECK (receipt_note IS NULL OR char_length(receipt_note) <= 600),
    receipt jsonb CHECK (receipt IS NULL OR jsonb_typeof(receipt) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fan_order_slot_order CHECK (
        start_slot IS NULL OR stop_slot IS NULL OR start_slot <= stop_slot
    ),
    UNIQUE (created_by, request_key),
    CHECK ((status = 'dispatched') = (receipt IS NULL AND receipted_at IS NULL)),
    CHECK ((status <> 'dispatched') = (receipt IS NOT NULL AND receipted_at IS NOT NULL))
);

-- 同棚至多一张未回执开机单：业务去重的数据库兜底，并发派单也不会重复出单。
CREATE UNIQUE INDEX fan_orders_one_open_per_shed
    ON fan_orders (shed) WHERE status = 'dispatched';
CREATE INDEX fan_orders_shed_shift ON fan_orders (shed, shift_code, created_at, id);
CREATE INDEX fan_orders_run ON fan_orders (run_id);
CREATE INDEX fan_orders_dataset ON fan_orders (dataset_id);

-- 回执/封班/定案事件同样进入既有审计流，另在 audit_events 中留痕。
