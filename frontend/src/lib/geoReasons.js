// Motivos da valida\u00e7\u00e3o de endere\u00e7o (backend routes_module._evaluate) em linguagem do usu\u00e1rio.
const REASONS = {
  cidade_divergente: "cidade n\u00e3o confere",
  uf_divergente: "estado (UF) n\u00e3o confere",
  numero_divergente: "n\u00famero n\u00e3o confere",
  numero_nao_identificado: "n\u00famero n\u00e3o localizado",
  logradouro_divergente: "rua n\u00e3o confere",
  bairro_divergente: "bairro n\u00e3o confere",
  cep_divergente: "CEP n\u00e3o confere",
  precisao_aproximada: "endere\u00e7o impreciso",
  sem_resultado: "endere\u00e7o n\u00e3o encontrado",
  resultado_ambiguo: "endere\u00e7o amb\u00edguo",
  coordenada_invalida: "coordenada inv\u00e1lida",
  logradouro: "falta a rua",
  numero: "falta o n\u00famero",
  cidade: "falta a cidade",
  uf: "falta o estado (UF)",
  faltando_logradouro: "falta a rua",
  faltando_numero: "falta o número",
  faltando_cidade: "falta a cidade",
  faltando_uf: "falta o estado (UF)",
  endereco_alterado_ou_coordenada_sem_validacao: "endereço alterado, aguardando validação",
  numero_interpolado_sem_cep: "número aproximado sem CEP",
  logradouro_parcial: "rua parcialmente conferida",
  sem_confirmacao_cep_ou_bairro: "sem confirmação de CEP/bairro",
  cep_nao_retornado: "CEP não confirmado",
  correspondencia_parcial: "correspondência parcial",
  cidade_nao_capturada_sem_evidencia: "cidade não capturada no Telecontrol — confirme a cidade na OS",
  api_key_ausente: "geocodificação não configurada neste ambiente",
};

export const geoReasonText = (reasons) => {
  const list = (reasons || []).map((r) => REASONS[r] || String(r).replace(/_/g, " "));
  return list.length ? list.join(", ") : "endere\u00e7o n\u00e3o validado";
};

export const geoBlockedMessage = (osNumbers) =>
  `OS ${osNumbers.join(", ")} sem localiza\u00e7\u00e3o validada. Verifique e corrija o endere\u00e7o na OS e toque em "Recalcular localiza\u00e7\u00e3o".`;

const FIELDS = {
  cidade: "cidade", uf: "estado (UF)", numero: "número", logradouro: "rua",
  bairro: "bairro", cep: "CEP", precisao: "precisão do ponto", endereco: "endereço",
  coordenada: "coordenada",
};

// Motivo específico: qual campo divergiu, cadastro vs Google.
// Ex.: "bairro: cadastro “Cidade Nova”, Google “Centro”".
export const geoReasonDetailText = (details) => {
  const parts = (details || []).map((d) => {
    const field = FIELDS[d.field] || d.field || "endereço";
    if (d.expected && d.got) return `${field}: cadastro “${d.expected}”, Google “${d.got}”`;
    if (d.expected) return `${field}: cadastro “${d.expected}”, Google não retornou`;
    if (d.got) return `${field}: Google retornou “${d.got}”`;
    return REASONS[d.code] || field;
  });
  return [...new Set(parts)].join("; ");
};

export const geoReasonFullText = (reasons, details) => {
  const detail = geoReasonDetailText(details);
  return detail || geoReasonText(reasons);
};
