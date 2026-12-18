# PEI e carga local

O teste usou 1.000 contas sintéticas distintas, SQLite temporário, armazenamento local, base vetorial vazia e modelo simulado. As APIs rodaram no mesmo processo do cliente ASGI. O teste do frontend requisitou apenas HTML de início e login no build de produção local.

| Cenário | Sucessos | Mediana | p95 | p99 |
|---|---:|---:|---:|---:|
| Navegação com fila | 1.000/1.000 | 5,753 s | 11,772 s | 12,315 s |
| Navegação após sair da fila | 1.000/1.000 | 34 ms | 166 ms | 227 ms |
| PEI com fila | 1.000/1.000 | 55,184 s | 103,659 s | 107,922 s |
| PEI após sair da fila | 1.000/1.000 | 531 ms | 667 ms | 726 ms |
| Perfil simultâneo após correção, desde o disparo coletivo | 1.000/1.000 | — | 6,393 s | — |
| HTML logo após anúncio de prontidão | 232/1.000 | — | — | — |
| HTML 1,2 s após anúncio | 1.000/1.000 | 1,516 s | 1,549 s | 1,554 s |
| HTML após aquecimento | 1.000/1.000 | 1,205 s | 1,385 s | 1,390 s |

O p95 indica o tempo em que 95% das requisições terminaram. Navegação e PEI tiveram cinco operações em andamento por vez, limitadas pelo script. A navegação levou 12,45 s e a geração de arquivos levou 109,01 s. A verificação dos documentos incluiu identificação e seções. Essas duas medições precederam a correção do pico de perfil.

No pico separado de perfil, a primeira tentativa esgotou as conexões e foi interrompida. Com limite de seis consultas por aplicação na rota, o lote terminou em 6,65 s. No frontend, três partidas imediatas tiveram 768 recusas de conexão cada. Verificar prontidão com uma requisição antes de encaminhar tráfego e investigar a causa no ambiente de destino.

## Reprodução local

Na raiz da IA, com ambiente e dependências de teste instalados, execute no PowerShell.

~~~powershell
.venv/Scripts/python tests/carga_pei.py 1000 5
.venv/Scripts/python tests/carga_pei.py 1000 5 --pico-perfil
~~~

Na raiz do frontend, após o build, execute cada cenário separadamente.

~~~powershell
node tests/carga-local.mjs frio
node tests/carga-local.mjs pronto
node tests/carga-local.mjs aquecido
~~~

Antes de dimensionar produção, medir em homologação com infraestrutura equivalente, banco remoto, armazenamento, cotas reais do provedor e navegadores carregando scripts e demais recursos. O teste local não determina a capacidade pública.
