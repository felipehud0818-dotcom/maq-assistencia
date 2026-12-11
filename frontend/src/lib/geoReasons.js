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
};

export const geoReasonText = (reasons) => {
  const list = (reasons || []).map((r) => REASONS[r] || String(r).replace(/_/g, " "));
  return list.length ? list.join(", ") : "endere\u00e7o n\u00e3o validado";
};

export const geoBlockedMessage = (osNumbers) =>
  `OS ${osNumbers.join(", ")} sem localiza\u00e7\u00e3o validada. Verifique e corrija o endere\u00e7o na OS e toque em "Recalcular localiza\u00e7\u00e3o".`;
