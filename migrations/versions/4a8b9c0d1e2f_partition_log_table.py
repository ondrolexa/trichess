"""Partition log table by month (PostgreSQL)

Revision ID: 4a8b9c0d1e2f
Revises: 3e5f7a9b1c2d
Create Date: 2026-12-09 23:00:00.000000

"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "4a8b9c0d1e2f"
down_revision = "3e5f7a9b1c2d"
branch_labels = None
depends_on = None

MAINTAIN_PARTITIONS_FN = r"""
CREATE OR REPLACE FUNCTION public.maintain_monthly_partitions(
    p_table_name text,
    p_current_date date,
    p_keep_hist integer
)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_parent_regclass regclass;
    v_owner_role      text;
    v_start_ts        timestamp without time zone;
    v_end_ts          timestamp without time zone;
    v_ym              text;
    v_new_part_name   text;
    v_prefix          text;
    v_part_count      integer;
    v_to_drop         integer;
    v_old_part_name   text;
BEGIN
    IF p_keep_hist < 0 THEN
        RAISE EXCEPTION 'p_keep_hist must be >= 0, got %', p_keep_hist;
    END IF;

    v_parent_regclass := format('public.%I', p_table_name)::regclass;

    SELECT pg_get_userbyid(c.relowner)
    INTO v_owner_role
    FROM pg_class c
    WHERE c.oid = v_parent_regclass;

    -- Create month partition for p_current_date: <p_table_name>_prtYYYYMM
    v_start_ts      := date_trunc('month', p_current_date::timestamp);
    v_end_ts        := v_start_ts + interval '1 month';
    v_ym            := to_char(v_start_ts, 'YYYYMM');
    v_new_part_name := format('%s_prt%s', p_table_name, v_ym);

    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF %s
         FOR VALUES FROM (%L) TO (%L);',
        v_new_part_name,
        v_parent_regclass,
        v_start_ts,
        v_end_ts
    );

    IF v_owner_role IS NOT NULL THEN
        EXECUTE format(
            'ALTER TABLE IF EXISTS public.%I OWNER TO %I;',
            v_new_part_name,
            v_owner_role
        );
    END IF;

    -- Count monthly partitions (<p_table_name>_prtYYYYMM) attached to the parent
    v_prefix := format('%s_prt', p_table_name);

    SELECT count(*)
    INTO v_part_count
    FROM pg_inherits i
    JOIN pg_class child ON child.oid = i.inhrelid
    JOIN pg_namespace n ON n.oid = child.relnamespace
    WHERE i.inhparent = v_parent_regclass
      AND n.nspname = 'public'
      AND child.relname ~ ('^' || regexp_replace(v_prefix, '([.+*?^$()[\]{}|\\])', '\\\1', 'g') || '[0-9]{6}$');

    -- Drop oldest monthly partitions until count <= p_keep_hist
    v_to_drop := v_part_count - p_keep_hist;

    WHILE v_to_drop > 0 LOOP
        SELECT child.relname
        INTO v_old_part_name
        FROM pg_inherits i
        JOIN pg_class child ON child.oid = i.inhrelid
        JOIN pg_namespace n ON n.oid = child.relnamespace
        WHERE i.inhparent = v_parent_regclass
          AND n.nspname = 'public'
          AND child.relname ~ ('^' || regexp_replace(v_prefix, '([.+*?^$()[\]{}|\\])', '\\\1', 'g') || '[0-9]{6}$')
        ORDER BY right(child.relname, 6) ASC
        LIMIT 1;

        EXIT WHEN v_old_part_name IS NULL;

        EXECUTE format('DROP TABLE IF EXISTS public.%I;', v_old_part_name);

        v_to_drop := v_to_drop - 1;
    END LOOP;
END;
$$;
"""


def upgrade():
    # 1. Create partitioned parent table
    op.execute(
        """
        CREATE TABLE public.log_partitioned (
            id integer NOT NULL DEFAULT nextval('public.log_id_seq'::regclass),
            level character varying(16) NOT NULL,
            message text NOT NULL,
            user_id integer,
            board_id integer,
            module character varying(64),
            created_at timestamp without time zone NOT NULL DEFAULT now(),
            CONSTRAINT log_partitioned_pkey PRIMARY KEY (id, created_at),
            CONSTRAINT log_partitioned_board_id_fkey FOREIGN KEY (board_id)
                REFERENCES public.triboard (id) MATCH SIMPLE
                ON UPDATE NO ACTION ON DELETE NO ACTION,
            CONSTRAINT log_partitioned_user_id_fkey FOREIGN KEY (user_id)
                REFERENCES public."user" (id) MATCH SIMPLE
                ON UPDATE NO ACTION ON DELETE NO ACTION
        ) PARTITION BY RANGE (created_at);
        """
    )

    op.execute(
        """
        CREATE INDEX ix_log_partitioned_level_created
            ON public.log_partitioned USING btree (level ASC NULLS LAST, created_at ASC NULLS LAST);
        """
    )

    # 2. Default partition for out-of-range timestamps
    op.execute(
        """
        CREATE TABLE public.log_prt_default
            PARTITION OF public.log_partitioned DEFAULT;
        """
    )

    # 3. Install partition maintenance function
    op.execute(MAINTAIN_PARTITIONS_FN)

    # 4. Pre-create monthly partitions for existing data + current & next month
    op.execute(
        """
        DO $$
        DECLARE
            v_month date;
            v_end   date := (date_trunc('month', CURRENT_DATE) + interval '1 month')::date;
            v_start date;
            v_name  text;
        BEGIN
            SELECT COALESCE(date_trunc('month', MIN(created_at))::date, date_trunc('month', CURRENT_DATE)::date)
            INTO v_start
            FROM public.log;

            v_month := LEAST(v_start, date_trunc('month', CURRENT_DATE)::date);

            WHILE v_month <= v_end LOOP
                v_name := format('log_prt%s', to_char(v_month, 'YYYYMM'));
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.log_partitioned
                     FOR VALUES FROM (%L) TO (%L);',
                    v_name,
                    v_month::timestamp,
                    (v_month + interval '1 month')::timestamp
                );
                v_month := (v_month + interval '1 month')::date;
            END LOOP;
        END;
        $$;
        """
    )

    # 5. Backfill existing rows & sync sequence
    op.execute(
        """
        INSERT INTO public.log_partitioned (id, level, message, user_id, board_id, module, created_at)
        SELECT id, level, message, user_id, board_id, module, COALESCE(created_at, now())
        FROM public.log;
        """
    )
    op.execute(
        """
        SELECT setval(
            'public.log_id_seq',
            COALESCE((SELECT MAX(id) FROM public.log_partitioned), 1),
            true
        );
        """
    )

    # 6. Atomic swap inside Alembic's transaction
    op.execute("ALTER SEQUENCE public.log_id_seq OWNED BY public.log_partitioned.id;")
    op.execute("DROP TABLE public.log;")
    op.execute("ALTER TABLE public.log_partitioned RENAME TO log;")
    op.execute("ALTER TABLE public.log RENAME CONSTRAINT log_partitioned_pkey TO log_pkey;")
    op.execute(
        "ALTER TABLE public.log RENAME CONSTRAINT log_partitioned_board_id_fkey TO log_board_id_fkey;"
    )
    op.execute(
        "ALTER TABLE public.log RENAME CONSTRAINT log_partitioned_user_id_fkey TO log_user_id_fkey;"
    )
    op.execute("ALTER INDEX public.ix_log_partitioned_level_created RENAME TO ix_log_level_created;")

def downgrade():
    op.execute(
        """
        CREATE TABLE public.log_unpartitioned (
            id integer NOT NULL DEFAULT nextval('public.log_id_seq'::regclass),
            level character varying(16) NOT NULL,
            message text NOT NULL,
            user_id integer,
            board_id integer,
            module character varying(64),
            created_at timestamp without time zone DEFAULT now(),
            CONSTRAINT log_unpartitioned_pkey PRIMARY KEY (id),
            CONSTRAINT log_unpartitioned_board_id_fkey FOREIGN KEY (board_id)
                REFERENCES public.triboard (id) MATCH SIMPLE
                ON UPDATE NO ACTION ON DELETE NO ACTION,
            CONSTRAINT log_unpartitioned_user_id_fkey FOREIGN KEY (user_id)
                REFERENCES public."user" (id) MATCH SIMPLE
                ON UPDATE NO ACTION ON DELETE NO ACTION
        );
        """
    )
    op.execute(
        """
        INSERT INTO public.log_unpartitioned (id, level, message, user_id, board_id, module, created_at)
        SELECT id, level, message, user_id, board_id, module, created_at
        FROM public.log;
        """
    )
    op.execute("ALTER SEQUENCE public.log_id_seq OWNED BY public.log_unpartitioned.id;")
    op.execute("DROP TABLE public.log;")
    op.execute("ALTER TABLE public.log_unpartitioned RENAME TO log;")
    op.execute("ALTER TABLE public.log RENAME CONSTRAINT log_unpartitioned_pkey TO log_pkey;")
    op.execute(
        "ALTER TABLE public.log RENAME CONSTRAINT log_unpartitioned_board_id_fkey TO log_board_id_fkey;"
    )
    op.execute(
        "ALTER TABLE public.log RENAME CONSTRAINT log_unpartitioned_user_id_fkey TO log_user_id_fkey;"
    )
    op.execute(
        """
        CREATE INDEX ix_log_level_created
            ON public.log USING btree (level ASC NULLS LAST, created_at ASC NULLS LAST);
        """
    )
    op.execute("DROP FUNCTION IF EXISTS public.maintain_monthly_partitions(text, date, integer);")