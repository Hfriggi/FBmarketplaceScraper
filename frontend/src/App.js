import { useEffect, useRef, useState } from 'react';
import './App.css';

const API_URL = (process.env.REACT_APP_API_URL || 'http://127.0.0.1:5000').replace(/\/$/, '');
const INITIAL_FILTERS = {
  baseLocation: 'indaial', radius: '20', minPrice: '', maxPrice: '',
  daysSinceListed: '7', sortBy: 'newest', itemCondition: '', deliveryMethod: 'all', exact: false,
};
const CITIES = { indaial: 'Indaial, SC', blumenau: 'Blumenau, SC' };
const CONDITIONS = {
  new: 'Novo', used_like_new: 'Usado — como novo',
  used_good: 'Usado — bom estado', used_fair: 'Usado — estado razoável',
};
const SUGGESTIONS = ['RTX 3060 Ti', 'Bicicleta', 'Notebook'];
const distanceFormat = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 1 });
const publicationFormat = new Intl.DateTimeFormat('pt-BR', { dateStyle: 'medium' });

function formatPublicationDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? publicationFormat.format(date) : null;
}

async function request(path, controller, body) {
  const timeout = setTimeout(() => controller.abort('timeout'), 100000);
  try {
    const options = body === undefined ? {} : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    };
    const response = await fetch(`${API_URL}${path}`, { ...options, signal: controller.signal });
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      throw new Error(data?.erro || `Não foi possível carregar os dados (HTTP ${response.status}).`);
    }
    return data;
  } catch (error) {
    if (controller.signal.reason === 'timeout') {
      throw new Error('A consulta demorou mais que o esperado. Tente novamente.');
    }
    if (error instanceof TypeError && !controller.signal.aborted) {
      throw new Error('Não foi possível conectar ao backend. Confira se ele está rodando na porta 5000.');
    }
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function ListingCard({ listing }) {
  const [imageFailed, setImageFailed] = useState(false);
  const [details, setDetails] = useState(null);
  const [detailStatus, setDetailStatus] = useState('idle');
  const [detailError, setDetailError] = useState('');
  const detailRequest = useRef(null);

  useEffect(() => () => detailRequest.current?.abort(), []);

  async function loadDetails() {
    if (detailRequest.current || details) return;
    const controller = new AbortController();
    detailRequest.current = controller;
    setDetailStatus('loading');
    setDetailError('');
    try {
      setDetails(await request(`/listings/${encodeURIComponent(listing.id)}`, controller));
      setDetailStatus('done');
    } catch (error) {
      if (!controller.signal.aborted || controller.signal.reason === 'timeout') {
        setDetailError(error.message);
        setDetailStatus('failed');
      }
    } finally {
      detailRequest.current = null;
    }
  }

  const place = listing.localizacao || 'Localização não informada';
  const distance = listing.distanciaKm;
  const photos = [...new Set((details?.imagens || []).filter(Boolean))];
  const published = formatPublicationDate(details?.dataPublicacao);
  const detailFields = [
    ['Condição', CONDITIONS[details?.condicao] || details?.condicao],
    ['Localização', details?.localizacao === 'Localização não informada' ? null : details?.localizacao],
    ['Publicado em', published],
  ].filter(([, value]) => value);

  return (
    <li className="listing-card">
      <div className="listing-media">
        {listing.imagem && !imageFailed ? (
          <img src={listing.imagem} alt={`Foto de ${listing.titulo}`} loading="lazy"
            onError={() => setImageFailed(true)} />
        ) : (
          <span className="photo-fallback">Foto indisponível</span>
        )}
      </div>
      <div className="listing-content">
        <p className="listing-price">{listing.preco || 'Preço não informado'}</p>
        <h3>{listing.titulo}</h3>
        <p className="listing-location">
          {place}{Number.isFinite(distance) && ` · ${distanceFormat.format(distance)} km aprox.`}
        </p>
        <div className="listing-actions">
          {listing.link && (
            <a className="facebook-link" href={listing.link} target="_blank" rel="noopener noreferrer"
              aria-label={`Abrir no Facebook: ${listing.titulo} (nova aba)`}>
              Abrir no Facebook <span aria-hidden="true">↗</span>
            </a>
          )}
          {listing.id && (
            <details onToggle={event => {
              if (event.currentTarget.open && detailStatus === 'idle') loadDetails();
            }}>
              <summary>{detailStatus === 'loading' ? 'Carregando detalhes…' : 'Detalhes do anúncio'}</summary>
              <div className="listing-details">
                {detailStatus === 'loading' && (
                  <p role="status">Buscando descrição e fotos no Facebook. A primeira abertura pode demorar.</p>
                )}
                {detailError && (
                  <>
                    <p className="detail-error" role="alert">{detailError}</p>
                    <button type="button" className="text-button" onClick={loadDetails}>Tentar novamente</button>
                  </>
                )}
                {details && (
                  <>
                    <p className="sr-only" role="status">Detalhes carregados.</p>
                    {detailFields.length > 0 && (
                      <dl className="detail-fields">
                        {detailFields.map(([label, value]) => (
                          <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
                        ))}
                      </dl>
                    )}
                    <p className="description">{details.descricao || 'Descrição não informada.'}</p>
                    {photos.length > 0 && (
                      <ul className="detail-photos" aria-label="Fotos do anúncio">
                        {photos.map((url, index) => (
                          <li key={url}>
                            <a href={url} target="_blank" rel="noopener noreferrer"
                              aria-label={`Abrir foto ${index + 1} em nova aba`}>
                              <img src={url} alt={`Foto ${index + 1} do anúncio`} loading="lazy" />
                            </a>
                          </li>
                        ))}
                      </ul>
                    )}
                  </>
                )}
              </div>
            </details>
          )}
        </div>
      </div>
    </li>
  );
}

function App() {
  const [query, setQuery] = useState('');
  const [filters, setFilters] = useState(INITIAL_FILTERS);
  const [page, setPage] = useState(null);
  const [pending, setPending] = useState(null);
  const [error, setError] = useState('');
  const activeRequest = useRef(null);
  const searchInput = useRef(null);
  const resultsHeading = useRef(null);
  const resultsKey = useRef(0);

  useEffect(() => () => activeRequest.current?.abort(), []);

  function changeFilter(event) {
    const { name, type, checked, value } = event.target;
    setFilters(current => ({ ...current, [name]: type === 'checkbox' ? checked : value }));
  }

  function changeSort(event) {
    const sortBy = event.target.value;
    setFilters(current => ({ ...current, sortBy }));
    if (page) runSearch(page.term, null, { ...page.filters, sortBy });
  }

  async function runSearch(term, continuation = null, selectedFilters = filters) {
    if (activeRequest.current) return;
    const keyword = term.trim();
    setError('');
    if (!continuation && !keyword) {
      setError('Digite o nome do item que você quer encontrar.');
      searchInput.current?.focus();
      return;
    }
    if (!continuation && selectedFilters.minPrice !== '' && selectedFilters.maxPrice !== ''
      && Number(selectedFilters.minPrice) > Number(selectedFilters.maxPrice)) {
      setError('O preço máximo precisa ser maior ou igual ao mínimo.');
      return;
    }

    const controller = new AbortController();
    activeRequest.current = controller;
    const key = continuation ? page.key : ++resultsKey.current;
    setPending(continuation ? 'more' : 'search');
    if (!continuation) {
      setPage(null);
      resultsHeading.current?.focus();
    }
    const body = continuation ? { cursor: continuation } : {
      ...selectedFilters,
      query: keyword,
      radius: Number(selectedFilters.radius),
      minPrice: selectedFilters.minPrice === '' ? null : Number(selectedFilters.minPrice),
      maxPrice: selectedFilters.maxPrice === '' ? null : Number(selectedFilters.maxPrice),
      daysSinceListed: selectedFilters.daysSinceListed === '' ? null : Number(selectedFilters.daysSinceListed),
      itemCondition: selectedFilters.itemCondition || null,
      limit: 12,
    };
    try {
      const data = await request('/scrape', controller, body);
      setPage(previous => {
        const listings = continuation ? [...previous.listings] : [];
        const existingIds = new Set(listings.map(item => item.id));
        for (const item of data.resultados || []) {
          if (!existingIds.has(item.id)) {
            listings.push(item);
            existingIds.add(item.id);
          }
        }
        return {
          key, listings, term: keyword, cursor: data.cursor,
          filters: continuation ? previous.filters : selectedFilters,
          city: data.consulta?.baseLocationLabel || CITIES[selectedFilters.baseLocation],
          radius: data.consulta?.radiusKm || selectedFilters.radius,
        };
      });
    } catch (error) {
      if (!controller.signal.aborted || controller.signal.reason === 'timeout') setError(error.message);
    } finally {
      activeRequest.current = null;
      if (!controller.signal.aborted || controller.signal.reason === 'timeout') setPending(null);
    }
  }

  const total = page?.listings.length || 0;
  return (
    <>
      <a className="skip-link" href="#busca">Pular para a busca</a>
      <header className="site-header">
        <div className="shell header-inner">
          <span className="brand">
            <span className="brand-mark" aria-hidden="true"><i /></span>
            Radar <span>Marketplace</span>
          </span>
          <a className="header-link" href="#resultados">Ir para resultados <span aria-hidden="true">↓</span></a>
        </div>
      </header>

      <main className="shell">
        <form id="search-form" onSubmit={event => { event.preventDefault(); runSearch(query); }}>
          <section className="search-hero" aria-labelledby="page-title">
            <div className="hero-copy">
              <h1 id="page-title">Encontre o que você procura.</h1>
              <p>Busque anúncios no Facebook Marketplace e abra seus favoritos direto no Facebook.</p>
            </div>
            <label className="sr-only" htmlFor="busca">O que você quer encontrar?</label>
            <div className="search-bar">
              <span className="search-icon" aria-hidden="true" />
              <input ref={searchInput} id="busca" type="search" value={query}
                placeholder="Ex.: RTX 3060 Ti, sofá ou bicicleta" autoComplete="off"
                onChange={event => setQuery(event.target.value)} />
              <button className="primary-button" type="submit" disabled={Boolean(pending)}>
                {pending === 'search' ? 'Buscando…' : 'Buscar'}
              </button>
            </div>
            <div className="suggestions" aria-label="Sugestões de busca">
              <span>Experimente:</span>
              {SUGGESTIONS.map(term => (
                <button key={term} type="button" disabled={Boolean(pending)}
                  onClick={() => { setQuery(term); runSearch(term); }}>{term}</button>
              ))}
            </div>
          </section>
        </form>

        <div className="workspace">
          <aside className="filters" aria-labelledby="filters-title">
            <div className="filters-heading">
              <h2 id="filters-title">Filtros</h2>
              <button className="text-button" type="button" onClick={() => setFilters(INITIAL_FILTERS)}>
                Limpar
              </button>
            </div>
            <label htmlFor="baseLocation">Cidade-base</label>
            <select form="search-form" id="baseLocation" name="baseLocation" value={filters.baseLocation} onChange={changeFilter}>
              {Object.entries(CITIES).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
            <label htmlFor="radius">Raio de busca</label>
            <select form="search-form" id="radius" name="radius" value={filters.radius} onChange={changeFilter}>
              {[5, 10, 20, 40, 60, 100, 150, 200, 500].map(radius => (
                <option key={radius} value={radius}>{radius} km</option>
              ))}
            </select>
            <fieldset className="price-fields">
              <legend>Faixa de preço (R$)</legend>
              <div>
                <label htmlFor="minPrice">Mínimo</label>
                <input form="search-form" id="minPrice" name="minPrice" type="number" min="0" step="1"
                  placeholder="Sem mínimo" value={filters.minPrice} onChange={changeFilter} />
              </div>
              <div>
                <label htmlFor="maxPrice">Máximo</label>
                <input form="search-form" id="maxPrice" name="maxPrice" type="number" min="0" step="1"
                  placeholder="Sem máximo" value={filters.maxPrice} onChange={changeFilter} />
              </div>
            </fieldset>
            <label htmlFor="daysSinceListed">Publicados</label>
            <select form="search-form" id="daysSinceListed" name="daysSinceListed"
              value={filters.daysSinceListed} onChange={changeFilter}>
              <option value="">Qualquer data</option>
              <option value="1">Último dia</option>
              <option value="7">Últimos 7 dias</option>
              <option value="30">Últimos 30 dias</option>
            </select>
            <details className="advanced">
              <summary>Mais filtros</summary>
              <label htmlFor="itemCondition">Condição</label>
              <select form="search-form" id="itemCondition" name="itemCondition" value={filters.itemCondition} onChange={changeFilter}>
                <option value="">Qualquer condição</option>
                {Object.entries(CONDITIONS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
              <label htmlFor="deliveryMethod">Entrega</label>
              <select form="search-form" id="deliveryMethod" name="deliveryMethod" value={filters.deliveryMethod} onChange={changeFilter}>
                <option value="all">Qualquer modalidade</option>
                <option value="local_pick_up">Retirada local</option>
                <option value="shipping">Envio</option>
              </select>
              <label className="checkbox-label">
                <input form="search-form" name="exact" type="checkbox" checked={filters.exact} onChange={changeFilter} />
                Exigir o termo no título
              </label>
            </details>
            <button className="secondary-button apply-button" type="submit" form="search-form" disabled={Boolean(pending)}>
              Aplicar filtros
            </button>
          </aside>

          <section className="results" aria-labelledby="resultados">
            <div className="results-heading">
              <div>
                <h2 id="resultados" ref={resultsHeading} tabIndex={-1}>Resultados</h2>
                {page && <p>{page.term} · {page.city} · raio solicitado: {page.radius} km</p>}
              </div>
              <div className="sort-control">
                <label htmlFor="sortBy">Ordenar por</label>
                <select form="search-form" id="sortBy" name="sortBy" value={filters.sortBy}
                  onChange={changeSort} disabled={Boolean(pending)}>
                  <option value="newest">Mais recentes</option>
                  <option value="suggested">Relevância</option>
                  <option value="distance">Menor distância</option>
                  <option value="price_asc">Menor preço</option>
                  <option value="price_desc">Maior preço</option>
                </select>
              </div>
            </div>

            <div role="status" className={pending || page ? 'results-status' : 'sr-only'}>
              {pending === 'search' ? 'Buscando no Marketplace… A primeira consulta pode demorar.'
                : pending === 'more' ? 'Carregando mais anúncios…'
                  : page ? `${total} ${total === 1 ? 'anúncio exibido' : 'anúncios exibidos'}` : ''}
            </div>
            {error && <div className="error-banner" role="alert">{error}</div>}

            {total > 0 && (
              <ul className="listings" aria-label="Anúncios do Marketplace">
                {page.listings.map(listing => (
                  <ListingCard key={`${page.key}-${listing.id}`} listing={listing} />
                ))}
              </ul>
            )}
            {!pending && !error && total === 0 && (
              <div className="empty-state">
                <span className="empty-icon" aria-hidden="true"><i /></span>
                <h3>{page ? 'Nenhum anúncio nesta página' : 'O que você quer encontrar?'}</h3>
                <p>{page ? 'Tente um termo mais curto, amplie o raio ou ajuste os filtros.'
                  : 'Digite um item na busca acima. As fotos, os preços e os links dos anúncios aparecem aqui.'}</p>
              </div>
            )}
            {page?.cursor && (
              <button className="secondary-button more-button" type="button" disabled={Boolean(pending)}
                onClick={() => runSearch(page.term, page.cursor)}>
                {pending === 'more' ? 'Carregando…' : 'Carregar mais anúncios'}
              </button>
            )}
          </section>
        </div>
      </main>
    </>
  );
}

export default App;
