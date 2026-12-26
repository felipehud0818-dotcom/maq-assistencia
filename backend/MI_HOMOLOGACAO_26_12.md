# Homologação MI — entrega 26/12 (velocidade, chamada de voz, visual, celular)

Base: branch `feature/mi-windows-resident-agent` @ 328e0e6 + alterações desta entrega (ainda não publicadas).
Publicação: 1 republicação com restart. Agente Windows: sem mudança (continua 2.5.0 na branch).

## 1. Velocidade (medido no preview, Meta Muse, streaming)
| Pergunta | Antes (total) | Depois (total) |
|---|---|---|
| "bom dia, tudo bem?" | 5,4 s | 2,6 s |
| "qual o status da OS 28013?" | 17,5 s | 5,6 s |
| "quantas OSs estão aguardando orçamento?" (1 ferramenta) | 14–20 s | ~12 s |
| "quais OSs estão no roteiro de amanhã?" (3 ferramentas encadeadas) | ~24 s | ~22–26 s (sem ganho) |

Mudanças: raciocínio por complexidade (`mi_intent._REASONING`: 0/1 → minimal, 2 → low, 3 → medium);
síntese depois das ferramentas com raciocínio mínimo (tarefas multi-frente mantêm o nível);
`buscar_roteiros` já devolve cliente/bairro/status de cada parada.
Teste: faça as 4 perguntas acima no celular e no PC e anote o tempo até a primeira palavra.

## 2. Chamada de voz com picture-in-picture
- Microfone abre a tela de chamada (fundo neutro, cronômetro, estado Ouvindo/Pensando/Falando, botão vermelho de encerrar).
- Contínua por padrão, termina só no botão de encerrar, barge-in e TTS por frase mantidos.
- Botão minimizar: Chrome/Edge no computador abrem janela PiP por cima de outros programas; sem suporte (celular) vira mini-player flutuante dentro da MI.
- Limite atual: a chamada vive na página da MI; trocar para outra tela do sistema encerra a chamada (próxima fatia).
Teste: abrir chamada → falar → minimizar → usar outro programa → falar por cima → expandir → encerrar; conferir mensagens no histórico.

## 3. Visual
- Empty state neutro (sem bloco vermelho/brilhos), sugestões com ícone cinza, placeholder curto, texto de ajuda some no celular, removida a frase "Histórico é a área principal…".

## 4. Celular em segundo plano
- Se a conexão do chat cair (app em segundo plano, troca de rede), a tela não mostra mais erro: acompanha a execução pelo servidor (`/mi/progress/{run_id}`), pausa enquanto a tela está oculta e mostra a resposta ao voltar, sem reenviar o pedido.
- Verificado no preview: conexão cortada logo após o envio → servidor concluiu em 4,4 s e gravou a resposta.
Teste: no celular, enviar pergunta e bloquear a tela/trocar de app; voltar após 10–30 s.

## 5. WhatsApp Web
- Sem alterações nesta entrega.

## Suíte
`pytest tests/test_mi*.py tests/test_geolocation.py tests/test_route_state.py` → 268 passando.
Correções de ambiente: `requirements.txt` resolvível (`stripe==14.4.2`, URL do litellm sem `#sha256`), `pypdf` instalado.
