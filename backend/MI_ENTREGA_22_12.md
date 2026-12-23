# MI — entrega 22/12/2026: roteiro único de teste

Um pull só até o topo da branch `feature/mi-windows-resident-agent`, uma
republicação (backend + frontend), restart do backend e agente do PC direto
para a **2.5.0** (reinstalar por cima; pareamento e perfil logado se mantêm).
Instruções anteriores de versões intermediárias não valem mais.

## Configuração única

1. Push (desktop/celular): `cd backend && python -m mi_notifications generate-vapid`,
   colar `MI_VAPID_PUBLIC_KEY`, `MI_VAPID_PRIVATE_KEY` (segredo, nunca commitar)
   e `MI_VAPID_SUBJECT=mailto:...` no env do backend e reiniciar. Sem isso,
   avisos chegam só no chat e a tela mostra "Push não configurado".
2. WhatsApp: conectar o WhatsApp Web uma vez pelo QR na janela da MI.
   Formulário de OS por link é opcional (`MI_WHATSAPP_OS_FORM_URL`); sem link,
   a MI pergunta os dados no próprio WhatsApp. A WhatsApp API oficial fica
   desligada salvo opt-in explícito (`MI_WHATSAPP_API_ENABLED=true` + `WA_*`).
3. Horários padrão 8h–19h America/Sao_Paulo (proatividade e atendimento
   WhatsApp), configuráveis por env/API. Cofre continua exigindo
   `MI_VAULT_KEY` no env do backend + restart.

## Teste na ordem

1. **Memória/inteligência**: "anota aí: sempre confira o roteiro antes de
   responder" → confirmação de aprendizado. Depois: "lista as regras e
   observações que os usuários passaram" → listagem real da memória.
   Ferramentas → Memória mostra/edita/apaga.
2. **Layout**: abrir `/mi` — histórico ocupa a tela com scroll próprio,
   Ferramentas recolhidas por padrão (scroll interno ao abrir; gaveta no
   celular), lista de conversas recolhível, composer sempre visível.
3. **Notificações**: Ferramentas → Notificações → ativar neste aparelho →
   enviar teste (push + "Avisos da MI"; clicar abre a conversa). No celular,
   instalar o PWA na tela inicial antes (obrigatório no iPhone).
4. **Proatividade**: dentro de 8h–19h, `POST /api/mi/proactivity/run
   {"force":true}` ou aguardar o ciclo: aviso novo/importante (Telecontrol
   Hisense/HQ, roteiro, ordem não atendida) chega no chat com botões de ação
   sugerida e push, sem duplicar.
5. **WhatsApp Web**: status em Ferramentas → WhatsApp (atendimento
   automático, pausar/retomar). De um número novo, mandar a primeira
   mensagem: recebe "Olá! Como posso te ajudar?" + formulário/perguntas;
   responder os dados → OS gerada, confirmação com número, usuário avisado
   no chat + push. Grupo não é respondido; "parar" encerra o automático.
6. **Celular em segundo plano**: pedir uma tarefa pelo celular e fechar a
   tela; conclusão/aprovação chega por push; ao reabrir, aprovar/continuar/
   finalizar pelo celular. PC offline: tarefa fica em fila com aviso.
7. **Voz**: microfone abre tela cheia contínua (sem botão de conversa
   contínua), falar e ouvir frase a frase, falar por cima interrompe e ela
   responde no contexto, X encerra e as mensagens estão no histórico.

## Limites honestos

Nada validado em Windows/Chrome/WhatsApp/Telecontrol reais nesta entrega —
testes locais com fakes. A leitura da lista de conversas do WhatsApp Web pelo
agente é heurística de DOM e precisa do teste real. Push exige VAPID no
servidor e permissão no aparelho; iPhone exige PWA instalado.
