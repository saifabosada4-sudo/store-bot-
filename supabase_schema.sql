-- =====================================================================
-- Supabase schema for the Telegram store bot
-- شغّله مرة واحدة: Supabase Dashboard -> SQL Editor -> New query -> Run
-- آمن لإعادة التشغيل (لا يحذف بيانات موجودة).
-- =====================================================================

-- 1) الجداول: كل صف = (id, data jsonb). data تحمل نفس بنية ملفات JSON الأصلية بالضبط.
create table if not exists public.products         (id text primary key, data jsonb not null default '{}'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.users            (id text primary key, data jsonb not null default '{}'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.ratings          (id text primary key, data jsonb not null default '[]'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.coupons          (id text primary key, data jsonb not null default '{}'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.tickets          (id text primary key, data jsonb not null default '{}'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.purchases        (id text primary key, data jsonb not null default '[]'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.payments         (id text primary key, data jsonb not null default '{}'::jsonb, updated_at timestamptz not null default now());  -- id = telegram_payment_charge_id (فريد => لا تكرار)
create table if not exists public.pending_payments (id text primary key, data jsonb not null default '{}'::jsonb, updated_at timestamptz not null default now());
create table if not exists public.bot_config       (id text primary key, data jsonb not null default 'null'::jsonb, updated_at timestamptz not null default now());

-- عمود مساعد للاستعلام عن الأرصدة من لوحة Supabase (للقراءة فقط، لا يستخدمه البوت)
alter table public.users
  add column if not exists points bigint
  generated always as (case when (data->>'points') ~ '^-?[0-9]+$' then (data->>'points')::bigint end) stored;

-- 2) تحديث updated_at تلقائيًا
create or replace function public.set_updated_at() returns trigger
language plpgsql set search_path = public as $$
begin new.updated_at = now(); return new; end $$;

do $$
declare t text;
begin
  foreach t in array array['products','users','ratings','coupons','tickets','purchases','payments','pending_payments','bot_config']
  loop
    execute format('drop trigger if exists trg_set_updated_at on public.%I', t);
    execute format('create trigger trg_set_updated_at before update on public.%I for each row execute function public.set_updated_at()', t);
  end loop;
end $$;

-- 3) الأمان: تفعيل RLS بدون أي Policy = رفض كامل لمفاتيح anon/authenticated.
--    البوت يستخدم المفتاح السري (secret / service_role) الذي يتجاوز RLS ولا يُكشف أبدًا للمستخدمين.
do $$
declare t text;
begin
  foreach t in array array['products','users','ratings','coupons','tickets','purchases','payments','pending_payments','bot_config']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from anon, authenticated', t);
  end loop;
end $$;

-- 4) إضافة نقاط الدفع بشكل ذري ومانع للتكرار:
--    نفس charge_id لا يُسجَّل مرتين ولا تُضاف نقاطه مرتين حتى لو وصل التحديث أكثر من مرة أو أُعيد تشغيل البوت.
create or replace function public.credit_payment(
  p_charge_id text, p_user_id bigint, p_points bigint, p_stars bigint, p_payload text, p_date bigint
) returns jsonb
language plpgsql
set search_path = public
as $$
declare
  v_new_payment int;
  v_updated int;
  v_points bigint;
begin
  insert into public.payments (id, data)
  values (p_charge_id, jsonb_build_object('user_id', p_user_id, 'points', p_points, 'stars', p_stars,
                                          'payload', p_payload, 'date', p_date))
  on conflict (id) do nothing;
  get diagnostics v_new_payment = row_count;

  insert into public.users (id, data)
  values (p_user_id::text, jsonb_build_object('points', 0, 'credited_payments', '[]'::jsonb))
  on conflict (id) do nothing;

  update public.users
     set data = jsonb_set(
           jsonb_set(data, '{points}', to_jsonb(coalesce((data->>'points')::bigint, 0) + p_points)),
           '{credited_payments}',
           coalesce(data->'credited_payments', '[]'::jsonb) || to_jsonb(p_charge_id))
   where id = p_user_id::text
     and not (coalesce(data->'credited_payments', '[]'::jsonb) @> to_jsonb(p_charge_id))
  returning (data->>'points')::bigint into v_points;
  get diagnostics v_updated = row_count;

  return jsonb_build_object('credited', v_updated > 0, 'payment_recorded', v_new_payment > 0, 'points', v_points);
end $$;

revoke all on function public.credit_payment(text, bigint, bigint, bigint, text, bigint) from public, anon, authenticated;
grant execute on function public.credit_payment(text, bigint, bigint, bigint, text, bigint) to service_role;
