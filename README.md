# FBmarketplaceScraper

Busca anúncios do Facebook Marketplace por HTTP usando o GraphQL interno do site
via [facebook-gql-scraper](https://github.com/XD-MHLOO/facebook-gql-scraper#search-marketplace).
O backend Flask não usa Bright Data, não abre navegador durante a busca e não pede
usuário nem senha. O React continua consumindo `POST /scrape`.

## Sessão e execução local

1. Entre manualmente na sua conta do Facebook e confirme que ela tem acesso ao
   Marketplace. Use o modo autenticado descrito na
   [documentação da biblioteca](https://github.com/XD-MHLOO/facebook-gql-scraper#authentication-modes)
   para preparar um JSON **somente com os cookies do Facebook**, no formato de
   lista de objetos com `name` e `value`.
2. Salve o arquivo em `backend/.marketplace-session/cookies.json`. Essa pasta é
   ignorada pelo Git e pelo build Docker. Para usar outro local, defina
   `FACEBOOK_COOKIES_FILE` no `.env` da raiz. Caminhos relativos são interpretados
   a partir de `backend`. Não reutilize o arquivo legado de cookies rastreado no Git.
3. Com Python 3.10+ e Node.js 18+, rode `.\start-all.ps1` na raiz. Se preferir
   Docker, use `docker compose up --build` com o arquivo no local padrão: o
   Compose monta `backend` em modo somente leitura e não lê o `.env` local
   para dentro do contêiner.

Interface: http://localhost:3000. API: http://localhost:5000.
`GET /health` informa se o arquivo está configurado, sem testar a sessão.
Se o Facebook recusar a sessão, atualize o arquivo local e inicie uma nova busca.

## Busca

`POST /scrape` recebe um objeto JSON:

```json
{
  "query": "RTX 3060 Ti",
  "baseLocation": "indaial",
  "minPrice": 500,
  "maxPrice": 1500,
  "radius": 100,
  "daysSinceListed": 7,
  "sortBy": "newest",
  "itemCondition": "used_good",
  "isStockAvailable": true,
  "deliveryMethod": "all",
  "exact": false,
  "includeDetails": false,
  "limit": 20
}
```

| Campo | Valores e comportamento |
| --- | --- |
| `query` | Palavra-chave obrigatória. |
| `baseLocation` | `indaial` (padrão) ou `blumenau`. Em vez da cidade, envie o par `latitude` e `longitude` para definir o centro. |
| `minPrice`, `maxPrice` | Preços inteiros na unidade da moeda do Marketplace, sem multiplicar por 100. Opcionais. |
| `radius` | 1–500 km; padrão 20 km. É enviado ao Marketplace. |
| `daysSinceListed` | 1–30; padrão 1. Envie `null` para não solicitar recência. |
| `sortBy` | `suggested`, `newest` (padrão), `distance`, `price_asc`, `price_desc`. |
| `itemCondition` | `new`, `used_like_new`, `used_good`, `used_fair`; omita para todas. |
| `isStockAvailable` | `true` (padrão), `false` ou `null` para omitir o filtro. |
| `deliveryMethod` | `all`, `local_pick_up` (padrão) ou `shipping`. Aplicado localmente quando o anúncio informa a modalidade. |
| `exact` | Se `true`, exige que o título contenha a expressão buscada, ignorando maiúsculas e minúsculas. |
| `includeDetails` | Se `true`, busca dados adicionais de cada anúncio; aumenta o número de requisições e a latência. |
| `limit` | Até 50 anúncios examinados por resposta; padrão 50. Filtros locais podem reduzir o número entregue. |

A resposta contém `resultados`, `total` (da resposta atual), `consulta` e
`cursor`. Se o cursor não for nulo, faça outro `POST /scrape` enviando somente
`{"cursor":"..."}`. O cursor expira após 15 minutos, ao reiniciar o backend ou
trocar a sessão, e pode ser descartado quando o cache local encher.

`GET /listings/<id>` busca os detalhes de um anúncio por ID: descrição,
atributos, imagens, vídeos, status e dados de entrega quando disponíveis.
Consultas bem-sucedidas de detalhes são reutilizadas por até dois minutos, na
mesma sessão do Facebook, sem nova chamada ao provedor.
A busca normal prioriza os campos do resultado de busca, sem fazer uma chamada
extra para completar cada anúncio. `distanciaKm`, quando disponível, é uma
estimativa em linha reta; sem coordenadas do anúncio, é `null`.

Os erros da API incluem `erro` e `codigo`: sessão ausente ou inválida (503),
sessão recusada (401), acesso negado (403), anúncio indisponível (404), cursor
expirado (410), limite do Facebook (429), falha do provedor (502) e timeout (504).
Na primeira consulta, o SDK carrega scripts públicos para localizar a operação
GraphQL. O backend dá até 90 segundos para a busca e mantém os metadados da
operação em memória para não repetir essa etapa após uma consulta bem-sucedida.
Ao testar pelo PowerShell, use `-TimeoutSec 100` para receber o erro do backend.
O GraphQL usado é interno, não uma API pública da Meta, e pode mudar.

## Oportunidades

Edite os tetos em reais e as frases no [monitor.json](./backend/monitor.json). Na aba
**Oportunidades**, escolha a cidade e o raio e clique em **Buscar oportunidades**.
O frontend consulta os modelos e as frases em sequência e reúne os resultados
em uma única lista, sem repetir o mesmo anúncio. A busca examina até 50
resultados por modelo e 12 por frase, dos últimos sete dias; não roda em segundo
plano nem agenda novas buscas.

Para as regras de preço, só entram anúncios em BRL com preço positivo e
estritamente abaixo do teto. O monitor confere o modelo no título e descarta
variantes Ti/Super e indicações de troca, entrada e defeito. Para PS4 e PS5,
a busca usa `console PS4` ou `console PS5` e o monitor exige que o título
identifique o console como produto principal. Jogos e acessórios avulsos ficam
de fora, mas kits com o console continuam elegíveis. Essa triagem não baixa
a descrição de cada anúncio.

A regra genérica `CANON` aceita câmeras e lentes da marca sem um teto próprio.
Um modelo Canon cadastrado separadamente usa apenas o próprio teto, mesmo se o
anúncio aparecer na busca genérica.

As frases são um critério separado, sem teto de preço: o título ou a descrição
precisa conter uma das expressões configuradas, sem distinguir acentos ou
maiúsculas. Se a busca por frase não trouxer a expressão no título, o backend
consulta os detalhes do candidato. “Abaixo da FIPE” é apenas texto do anúncio;
o monitor não verifica a tabela FIPE. A cobertura depende do que o Marketplace
devolve para cada busca.

**Consultar baratos** executa apenas as regras com teto, sem pesquisar
as frases. O cliente não precisa enviar modelo nem palavra-chave:

```http
POST /oportunidades/consultar-baratos
Content-Type: application/json

{"baseLocation":"indaial","radius":65}
```

Por padrão, a API responde um JSON agregado com `resultados`, `total`,
`concluidas` e `falhas`. O frontend solicita `Accept: application/x-ndjson`
para mostrar progresso e anúncios à medida que cada modelo termina. Se houver
falha em parte das consultas, os anúncios já encontrados continuam visíveis.
