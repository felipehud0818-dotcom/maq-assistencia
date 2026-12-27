# MI: avatar e voz (ElevenLabs) — configuração

A chamada de voz da MI mostra o avatar oficial (imagem otimizada em
`frontend/src/assets/miAvatar.js` (data URI webp 256/512)) e fala com a voz
da MI via ElevenLabs, em streaming frase a frase. O modelo 3D atual é
estático (sem rig/blendshapes), então o avatar animado é a imagem com
anel de voz reativo; 3D falando fica como evolução após rigging.

## Variáveis (backend)

| Variável | Valor | Obrigatória |
|---|---|---|
| `ELEVENLABS_API_KEY` | chave da conta ElevenLabs | sim, para a voz dela |
| `ELEVENLABS_VOICE_ID` | `q0vgg5DmHqcpOMWgaYsu` (padrão no código) | não |
| `ELEVENLABS_MODEL` | `eleven_flash_v2_5` (padrão; rápido, pt-BR) | não |
| `MI_VOICE_ELEVENLABS_ENABLED` | `true` (padrão) / `false` desliga | não |

A chave vai **só no env do serviço do backend** (nunca no frontend, no
chat ou no repositório). Depois de definir, reiniciar o backend.
Conferir em `GET /api/version` (`mi_voice_elevenlabs_configured: true`)
ou `GET /api/mi/voice/status` (autenticado, sem expor a chave).

## Comportamento

- Endpoint `POST /api/mi/voice/tts` (autenticado) recebe uma frase e
  devolve MP3 em streaming; a confirmação "Entendi. Vou..." e as frases
  da resposta são faladas na voz dela, com cache de frases repetidas
  para economizar crédito.
- Interromper falando por cima (barge-in) ou encerrar corta o áudio na
  hora. Navegar pelo sistema minimiza para o miniplayer com o avatar;
  a chamada não interrompe.
- Na chamada a voz é sempre a da MI (ElevenLabs): sem pular frase e sem
  cair para a voz do navegador. Falha transitória (rede, timeout,
  limite) tenta de novo com backoff na mesma frase, com pré-busca da
  próxima enquanto a atual toca. Falha definitiva (chave, crédito,
  voice ID) pausa a chamada mostrando o motivo exato; a frase fica na
  fila e o "Tentar de novo" retoma a mesma frase.
- A chamada é amarrada à conversa aberta na tela da MI: iniciar a voz
  num chat novo começa contexto novo automaticamente. Dentro da
  chamada há botão "Nova conversa" para recomeçar sem encerrar.

## Custo

A ElevenLabs cobra por caractere sintetizado. Frases repetidas saem do
cache do servidor; respostas longas são resumidas para fala. Acompanhe
o consumo no painel da ElevenLabs e defina um teto mensal de créditos
na conta se quiser limitar o gasto.
