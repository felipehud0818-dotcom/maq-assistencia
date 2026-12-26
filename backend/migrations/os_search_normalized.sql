-- Busca tolerante de OSs: aceleração opcional no Supabase/Postgres.
-- A busca funciona sem esta migração (candidatos amplos + score em
-- backend/os_search.py). Aplicar no SQL Editor do Supabase quando a base
-- crescer: coluna normalizada (sem acento, grafia canônica) + índice
-- trigram para a etapa de candidatos ficar rápida e precisa no banco.

create extension if not exists unaccent;
create extension if not exists pg_trgm;

-- Normalização espelhando os_search.normalize/canon (sem acento, y→i,
-- letra dobrada colapsada é aproximada aqui só por unaccent+lower; a
-- precisão final continua no score em código).
create or replace function public.os_search_norm(txt text)
returns text language sql immutable as $$
  select lower(unaccent(coalesce(txt, '')))
$$;

alter table public.service_orders
  add column if not exists search_text text
  generated always as (
    public.os_search_norm(
      coalesce(os_number,'') || ' ' || coalesce(customer_name,'') || ' ' ||
      coalesce(address,'') || ' ' || coalesce(number,'') || ' ' ||
      coalesce(neighborhood,'') || ' ' || coalesce(city,'') || ' ' ||
      coalesce(phone1,'') || ' ' || coalesce(phone2,'') || ' ' ||
      coalesce(product,'') || ' ' || coalesce(brand,'') || ' ' ||
      coalesce(model,'') || ' ' || coalesce(technician,'') || ' ' ||
      coalesce(status,'')
    )
  ) stored;

create index if not exists service_orders_search_text_trgm
  on public.service_orders using gin (search_text gin_trgm_ops);
