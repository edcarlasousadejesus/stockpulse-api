"""Nuvem do StockPulse: guarda no banco o estado do app, o cardápio publicado e a caixa de pedidos do cardápio.

Três blocos:
  1. /estado                      o app inteiro (insumos, fichas, vendas, estoque...) por estabelecimento, com controle de versão.
  2. /estabelecimento/cardapio    o gestor publica o cardápio; /publico/{slug}/... entrega ao cliente só o que ele pode ver.
  3. /publico/{slug}/pedido-cardapio  o cliente envia o pedido; o servidor recalcula o preço e guarda na caixa;
                                      o app do gestor busca em /pedidos-cardapio/pendentes e confirma em .../importado.
Nada de custo, margem, estoque ou cupons sai nas rotas públicas.
"""
import json
import re
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .core import Ctx, auditar, contexto, get_conn, ip_do_cliente, resp, so_gestao
from .publico import _loja, limitar

router = APIRouter()
MAX_ESTADO = 8_000_000      # caracteres do JSON do app inteiro
MAX_CARDAPIO = 6_000_000
PAGAMENTOS_PADRAO = [{"nome": n, "taxaPct": 0.0, "ativo": True} for n in ("Pix", "Cartão", "Dinheiro")]


# ----------------------------------------------------------------------------------------------
# 1. Estado do app
# ----------------------------------------------------------------------------------------------
class EstadoIn(BaseModel):
    dados: dict
    versao_base: int = Field(default=0, ge=0)


@router.get("/estado/versao")
def versao_estado(ctx: Ctx = Depends(contexto), conn=Depends(get_conn)):
    r = conn.execute("select versao, atualizado_em from estado_app where estabelecimento_id = %s", (ctx.estab,)).fetchone()
    return resp({"versao": r["versao"] if r else 0, "atualizado_em": r["atualizado_em"] if r else None})


@router.get("/estado")
def ver_estado(ctx: Ctx = Depends(contexto), conn=Depends(get_conn)):
    r = conn.execute("select dados, versao, atualizado_em from estado_app where estabelecimento_id = %s", (ctx.estab,)).fetchone()
    return resp({"dados": r["dados"] if r else None, "versao": r["versao"] if r else 0, "atualizado_em": r["atualizado_em"] if r else None})


@router.put("/estado")
def salvar_estado(b: EstadoIn, ctx: Ctx = Depends(contexto), conn=Depends(get_conn)):
    """Grava só se versao_base for a versão atual (evita um aparelho apagar o trabalho do outro sem saber)."""
    if len(json.dumps(b.dados, ensure_ascii=False)) > MAX_ESTADO:
        raise HTTPException(413, "dados grandes demais: reduza o tamanho das fotos")
    r = conn.execute(
        """insert into estado_app (estabelecimento_id, dados, versao) values (%s, %s, 1)
           on conflict (estabelecimento_id) do update
             set dados = excluded.dados, versao = estado_app.versao + 1, atualizado_em = now()
             where estado_app.versao = %s
           returning versao, atualizado_em""",
        (ctx.estab, Jsonb(b.dados), b.versao_base),
    ).fetchone()
    if r is None:
        atual = conn.execute("select versao from estado_app where estabelecimento_id = %s", (ctx.estab,)).fetchone()
        conn.rollback()
        return resp({"detail": "outro aparelho salvou antes: sincronize e tente de novo", "versao": atual["versao"] if atual else 0}, 409)
    conn.commit()
    return resp({"versao": r["versao"], "atualizado_em": r["atualizado_em"]})


# ----------------------------------------------------------------------------------------------
# 2. Cardápio publicado
# ----------------------------------------------------------------------------------------------
def _txt(v, n):
    return v.strip()[:n] if isinstance(v, str) and v.strip() else None


def _num(v, minimo=0.0, maximo=100000.0):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(x, 2) if minimo <= x <= maximo else None  # NaN e infinito também caem aqui


def _img(v):
    if not isinstance(v, str):
        return None
    if v.startswith("https://") and len(v) <= 500 and " " not in v:
        return v
    if len(v) <= 400_000 and re.fullmatch(r"data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+", v):
        return v
    return None


def sanitizar(d: dict) -> dict:
    """Aceita só uma lista fixa de campos, com limites. Custos, ingredientes e estoque nunca passam."""
    m = d.get("marca") if isinstance(d.get("marca"), dict) else {}
    zap = re.sub(r"\D", "", str(m.get("zap") or ""))
    cor = m.get("cor") if isinstance(m.get("cor"), str) and re.fullmatch(r"#[0-9a-fA-F]{6}", m["cor"]) else None
    marca = {
        "nome": _txt(m.get("nome"), 80), "slogan": _txt(m.get("slogan"), 120), "zap": zap if 10 <= len(zap) <= 13 else None,
        "horario": _txt(m.get("horario"), 60), "bairro": _txt(m.get("bairro"), 120), "tempoEntrega": _txt(m.get("tempoEntrega"), 30),
        "pedidoMinimo": _num(m.get("pedidoMinimo")) or 0.0, "banner": _img(m.get("banner")), "logo": _img(m.get("logo")), "cor": cor,
    }
    e = d.get("entrega") if isinstance(d.get("entrega"), dict) else {}
    bairros, vistos = [], set()
    for b in (e.get("bairros") or [])[:200]:
        nome = _txt(b.get("nome"), 60) if isinstance(b, dict) else None
        if nome and nome not in vistos:
            vistos.add(nome)
            bairros.append({"nome": nome, "taxa": _num(b.get("taxa")) or 0.0})
    pags = []
    for p in (e.get("pagamentos") or [])[:10]:
        nome = _txt(p.get("nome"), 40) if isinstance(p, dict) else None
        if nome:
            pags.append({"nome": nome, "taxaPct": _num(p.get("taxaPct"), 0, 30) or 0.0, "ativo": p.get("ativo") is not False})
    entrega = {"bairros": bairros, "freteGratis": _num(e.get("freteGratis")) or 0.0, "pagamentos": pags}
    fichas, nomes = [], set()
    for f in (d.get("fichas") or [])[:300]:
        if not isinstance(f, dict) or f.get("ativo") is False:
            continue
        n, preco = _txt(f.get("n"), 80), _num(f.get("preco"), 0.01)
        if not n or preco is None or n in nomes:
            continue
        nomes.add(n)
        ads, an_vistos = [], set()
        for a in (f.get("adicionais") or [])[:40]:
            an = _txt(a.get("n"), 60) if isinstance(a, dict) else None
            if an and an not in an_vistos:
                an_vistos.add(an)
                ads.append({"n": an, "p": _num(a.get("p")) or 0.0, "groupTitle": _txt(a.get("groupTitle"), 40),
                            "maxSelection": int(_num(a.get("maxSelection"), 0, 50) or 0)})
        fichas.append({
            "n": n, "categoria": _txt(f.get("categoria"), 40) or "Geral", "preco": preco, "promo": _num(f.get("promo"), 0.01),
            "precoOriginal": _num(f.get("precoOriginal"), 0.01), "desc": _txt(f.get("desc"), 300), "foto": _img(f.get("foto")),
            "badge": _txt(f.get("badge"), 24), "bestSeller": bool(f.get("bestSeller")), "esgotado": bool(f.get("esgotado")), "adicionais": ads,
        })
    cupons = []
    for c in (d.get("cupons") or [])[:100]:
        cod, val = (_txt(c.get("codigo"), 30) if isinstance(c, dict) else None), (_num(c.get("valor"), 0.01) if isinstance(c, dict) else None)
        if cod and val:
            cupons.append({"codigo": cod.upper(), "tipo": "pct" if c.get("tipo") == "pct" else "fixo", "valor": val,
                           "limite_uso": int(_num(c.get("limite_uso"), 0, 1000000) or 0)})
    return {"publico": {"marca": marca, "entrega": entrega, "fichas": fichas}, "cupons": cupons}


class CardapioIn(BaseModel):
    dados: dict


@router.put("/estabelecimento/cardapio")
def publicar_cardapio(b: CardapioIn, ctx: Ctx = Depends(so_gestao), conn=Depends(get_conn)):
    if len(json.dumps(b.dados, ensure_ascii=False)) > MAX_CARDAPIO:
        raise HTTPException(413, "cardápio grande demais: reduza o tamanho das fotos")
    d = sanitizar(b.dados)
    if not d["publico"]["fichas"]:
        raise HTTPException(422, "nenhum produto ativo com preço para publicar")
    conn.execute(
        """insert into cardapio_publicado (estabelecimento_id, dados) values (%s, %s)
           on conflict (estabelecimento_id) do update set dados = excluded.dados, atualizado_em = now()""",
        (ctx.estab, Jsonb(d)),
    )
    e = conn.execute("update estabelecimentos set cardapio_publico = true where id = %s returning slug", (ctx.estab,)).fetchone()
    auditar(conn, ctx, f"publicou o cardápio ({len(d['publico']['fichas'])} itens)")
    conn.commit()
    return resp({"slug": e["slug"], "itens": len(d["publico"]["fichas"])})


@router.get("/publico/{slug}/cardapio-completo")
def cardapio_completo(slug: str, conn=Depends(get_conn)):
    e = _loja(conn, slug)
    r = conn.execute("select dados, atualizado_em from cardapio_publicado where estabelecimento_id = %s", (e["id"],)).fetchone()
    if r is None:
        raise HTTPException(404, "cardápio ainda não publicado")
    out = resp({**r["dados"]["publico"], "slug": slug, "atualizado_em": r["atualizado_em"]})
    out.headers["Cache-Control"] = "public, max-age=10"
    return out


def _cupom(conn, estab, cupons, codigo):
    cod = (codigo or "").strip().upper()
    c = next((x for x in cupons if x["codigo"] == cod), None)
    if c is None:
        raise HTTPException(404, "cupom não encontrado")
    if c["limite_uso"]:
        n = conn.execute("select count(*) n from pedidos_cardapio where estabelecimento_id = %s and dados->>'cupom' = %s", (estab, cod)).fetchone()["n"]
        if n >= c["limite_uso"]:
            raise HTTPException(409, "este cupom atingiu o limite de uso")
    return c


class CupomIn(BaseModel):
    codigo: str = Field(min_length=1, max_length=30)


@router.post("/publico/{slug}/cupom")
def validar_cupom(slug: str, b: CupomIn, req: Request, conn=Depends(get_conn)):
    e = _loja(conn, slug)
    limitar(("cupom", ip_do_cliente(req), slug))
    r = conn.execute("select dados from cardapio_publicado where estabelecimento_id = %s", (e["id"],)).fetchone()
    if r is None:
        raise HTTPException(404, "cardápio ainda não publicado")
    c = _cupom(conn, e["id"], r["dados"]["cupons"], b.codigo)
    return resp({"codigo": c["codigo"], "tipo": c["tipo"], "valor": c["valor"]})


# ----------------------------------------------------------------------------------------------
# 3. Pedido do cardápio
# ----------------------------------------------------------------------------------------------
class LinhaIn(BaseModel):
    n: str = Field(min_length=1, max_length=80)
    q: int = Field(ge=1, le=50)
    opts: list[str] = Field(default_factory=list, max_length=20)
    obs: Optional[str] = Field(default=None, max_length=200)


class PedidoCardapioIn(BaseModel):
    cliente: str = Field(min_length=2, max_length=80)
    tel: str = Field(max_length=30)
    tipo: Literal["entrega", "retirada"] = "retirada"
    bairro: Optional[str] = Field(default=None, max_length=60)
    rua: Optional[str] = Field(default=None, max_length=100)
    numero: Optional[str] = Field(default=None, max_length=20)
    comp: Optional[str] = Field(default=None, max_length=80)
    pagamento: str = Field(min_length=1, max_length=40)
    troco: Optional[str] = Field(default=None, max_length=20)
    obs: Optional[str] = Field(default=None, max_length=300)
    cupom: Optional[str] = Field(default=None, max_length=30)
    itens: list[LinhaIn] = Field(min_length=1, max_length=30)


def calcular(snap: dict, p: PedidoCardapioIn, cupom: Optional[dict]) -> dict:
    """Preços sempre do cardápio publicado: o que o navegador mandar de valor é ignorado."""
    fichas = {f["n"]: f for f in snap["fichas"]}
    linhas, sub = [], 0.0
    for l in p.itens:
        f = fichas.get(l.n)
        if f is None:
            raise HTTPException(422, f"item indisponível: {l.n}")
        if f["esgotado"]:
            raise HTTPException(409, f"{l.n} esgotou")
        ads = {a["n"]: a for a in f["adicionais"]}
        if len(set(l.opts)) != len(l.opts) or any(o not in ads for o in l.opts):
            raise HTTPException(422, f"adicional inválido em {l.n}")
        unit = round((f["promo"] or f["preco"]) + sum(ads[o]["p"] for o in l.opts), 2)
        sub += unit * l.q
        linhas.append({"n": l.n, "q": l.q, "opts": l.opts, "obs": l.obs, "preco": unit})
    sub = round(sub, 2)
    minimo = snap["marca"].get("pedidoMinimo") or 0
    if minimo and sub < minimo:
        raise HTTPException(422, f"pedido mínimo de R$ {minimo:.2f}".replace(".", ","))
    desc = 0.0
    if cupom:
        desc = round(sub * cupom["valor"] / 100, 2) if cupom["tipo"] == "pct" else min(sub, cupom["valor"])
    ent, frete = snap["entrega"], 0.0
    if p.tipo == "entrega":
        b = next((x for x in ent["bairros"] if x["nome"] == p.bairro), None)
        if b is None:
            raise HTTPException(422, "escolha um bairro de entrega válido")
        if not (p.rua and p.rua.strip() and p.numero and p.numero.strip()):
            raise HTTPException(422, "informe a rua e o número para a entrega")
        frete = 0.0 if (ent["freteGratis"] and sub >= ent["freteGratis"]) else b["taxa"]
    pags = [x for x in ent["pagamentos"] if x["ativo"]] or PAGAMENTOS_PADRAO
    pg = next((x for x in pags if x["nome"] == p.pagamento), None)
    if pg is None:
        raise HTTPException(422, "forma de pagamento indisponível")
    base = max(0.0, sub - desc) + frete
    taxa = round(base * pg["taxaPct"] / 100, 2) if pg["taxaPct"] else 0.0
    return {"linhas": linhas, "sub": sub, "desc": round(desc, 2), "frete": frete, "taxaPag": taxa, "total": round(base + taxa, 2)}


@router.post("/publico/{slug}/pedido-cardapio")
def pedido_cardapio(slug: str, p: PedidoCardapioIn, req: Request, conn=Depends(get_conn)):
    e = _loja(conn, slug)
    limitar((ip_do_cliente(req), slug))
    tel = re.sub(r"\D", "", p.tel)
    if not 10 <= len(tel) <= 13:
        raise HTTPException(422, "informe um WhatsApp válido com DDD")
    r = conn.execute("select dados from cardapio_publicado where estabelecimento_id = %s", (e["id"],)).fetchone()
    if r is None:
        raise HTTPException(404, "cardápio ainda não publicado")
    cupom = _cupom(conn, e["id"], r["dados"]["cupons"], p.cupom) if p.cupom and p.cupom.strip() else None
    c = calcular(r["dados"]["publico"], p, cupom)
    reg = {"cliente": p.cliente.strip(), "tel": tel, "tipo": p.tipo, "bairro": p.bairro, "rua": p.rua, "numero": p.numero, "comp": p.comp,
           "pagamento": p.pagamento, "troco": p.troco, "obs": p.obs, "cupom": cupom["codigo"] if cupom else "", **c}
    row = conn.execute("insert into pedidos_cardapio (estabelecimento_id, dados) values (%s, %s) returning id", (e["id"], Jsonb(reg))).fetchone()
    conn.execute("insert into auditoria (estabelecimento_id, usuario_nome, perfil, acao) values (%s, 'cardápio', 'cliente', %s)",
                 (e["id"], f"pedido #{row['id']} recebido pelo cardápio"))
    conn.commit()
    return resp({"numero": row["id"], "total": c["total"], "sub": c["sub"], "desc": c["desc"], "frete": c["frete"], "taxaPag": c["taxaPag"],
                 "mensagem": "Pedido recebido! Em instantes o restaurante confirma."}, 201)


@router.get("/pedidos-cardapio/pendentes")
def pedidos_pendentes(ctx: Ctx = Depends(contexto), conn=Depends(get_conn)):
    rows = conn.execute("select id, criado_em, dados from pedidos_cardapio where estabelecimento_id = %s and not importado order by id limit 50", (ctx.estab,)).fetchall()
    return resp(rows)


@router.post("/pedidos-cardapio/{pid}/importado")
def pedido_importado(pid: int, ctx: Ctx = Depends(contexto), conn=Depends(get_conn)):
    r = conn.execute("update pedidos_cardapio set importado = true where id = %s and estabelecimento_id = %s returning id", (pid, ctx.estab)).fetchone()
    if r is None:
        raise HTTPException(404, "pedido não encontrado")
    conn.commit()
    return resp({"id": r["id"]})
