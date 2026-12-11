import React, { useState, useEffect } from 'react';
import axios from 'axios';
import { toast } from 'sonner';
import { Loader2, Check, Maximize2 } from 'lucide-react';
import { useAuth } from '../context/AuthContext';

const API = `${process.env.REACT_APP_BACKEND_URL || ''}/api`;

const OS_FIELDS = [
  ['registration_date', 'Data de Registro'], ['attendance_date', 'Data de Atendimento'],
  ['service_type', 'Tipo de Atendimento'], ['visit_fee', 'Taxa de Visita'],
  ['customer_name', 'Nome Completo', 2], ['email', 'Email'], ['phone1', 'Celular 1'],
  ['phone2', 'Celular 2'], ['landline', 'Fixo'], ['cep', 'CEP'], ['address', 'Endereço', 2],
  ['number', 'Número'], ['neighborhood', 'Bairro'], ['city', 'Cidade'], ['state', 'UF'],
  ['complement', 'Complemento'], ['reference_point', 'Ponto de Referência', 2],
  ['product', 'Produto'], ['brand', 'Marca'], ['model', 'Modelo'], ['serial_number', 'Número de Série'],
  ['batch', 'Batch (Versão Produto)'],
  ['reported_defect', 'Defeito Reclamado', 4, true], ['observations', 'Observações', 4, true],
];

const ROUTE_OS_FIELDS = [
  ['customer_name', 'Nome Completo', 2],
  ['registration_date', 'Data de Registro'],
  ['service_type', 'Tipo de Atendimento'],
  ['product', 'Produto'],
  ['brand', 'Marca'],
  ['model', 'Modelo'],
  ['reported_defect', 'Defeito Reclamado', 4, true],
  ['email', 'Email'],
  ['cep', 'CEP'],
  ['address', 'Endereço', 2],
  ['number', 'Número'],
  ['neighborhood', 'Bairro'],
  ['city', 'Cidade'],
  ['state', 'UF'],
  ['complement', 'Complemento', 2],
];

const ROUTE_PHOTOS = [
  { id: 1, label: 'Instalação do Produto' },
  { id: 2, label: 'Instalação do Produto' },
  { id: 3, label: 'Local onde o Produto está instalado' },
  { id: 4, label: 'Instalação Elétrica' },
  { id: 5, label: 'Nº de Série' },
  { id: 6, label: 'Peça Avariada' },
  { id: 7, label: 'Defeito/Erro Encontrado' },
  { id: 8, label: 'Defeito/Erro Encontrado' },
];

const LAUDO_FIELDS = [
  ['technical_diagnosis', 'Diagnóstico Técnico', 2, true], ['required_parts', 'Peças Necessárias', 2, true],
  ['technician', 'Técnico', 2], ['voltage_f1f2', 'Tensão F1+F2'], ['voltage_f1_terra', 'Tensão F1+Terra'],
  ['voltage_f2_terra', 'Tensão F2+Terra'],
];

const inputCls = 'w-full rounded-md border border-gray-200 bg-white px-2 py-1 text-xs text-gray-800 focus:border-gray-900 focus:outline-none focus:ring-1 focus:ring-gray-900';
const spanCls = { 1: '', 2: 'sm:col-span-2', 4: 'col-span-full' };

const Field = ({ label, span = 1, multiline, testId, ...props }) => (
  <label className={`flex flex-col gap-0.5 ${spanCls[span]}`}>
    <span className="text-[10px] font-medium uppercase tracking-wide text-gray-400">{label}</span>
    {multiline
      ? <textarea rows={2} className={`${inputCls} resize-y`} data-testid={testId} {...props} />
      : <input className={inputCls} data-testid={testId} {...props} />}
  </label>
);

export const OrderInlineEditor = ({
  order,
  statuses,
  onPatch,
  onOpenFull,
  variant = 'default',
  getAuthHeader: getAuthHeaderProp,
}) => {
  const auth = useAuth();
  const requestHeaders = getAuthHeaderProp || auth.getAuthHeader;
  const isRoutesVariant = variant === 'routes';
  const [tab, setTab] = useState('os');
  const [draft, setDraft] = useState(order);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  useEffect(() => { setDraft(order); }, [order.os_number]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = async (key, value) => {
    if ((order[key] ?? '') === (value ?? '')) return;
    setSaving(true);
    try {
      await axios.put(`${API}/service-orders/${encodeURIComponent(order.os_number)}`, { [key]: value }, requestHeaders());
      onPatch(order.os_number, { [key]: value });
      setSaved(true);
      setTimeout(() => setSaved(false), 1500);
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Erro ao salvar campo');
      setDraft((d) => ({ ...d, [key]: order[key] }));
    } finally { setSaving(false); }
  };

  const bind = (key) => ({
    value: draft[key] ?? '',
    onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.value })),
    onBlur: (e) => save(key, e.target.value),
  });

  const savePhoto = async (photoId, value) => {
    if (!isRoutesVariant || photoId < 1 || photoId > 8) return;

    const key = `photo_${photoId}`;

    setDraft((current) => ({ ...current, [key]: value }));

    try {
      await axios.put(
        `${API}/service-orders/${encodeURIComponent(order.os_number)}`,
        { [key]: value },
        requestHeaders()
      );

      onPatch(order.os_number, { [key]: value });
      setSaved(true);
      setTimeout(() => setSaved(false), 1500);
    } catch (error) {
      toast.error(error.response?.data?.detail || `Falha ao salvar foto ${photoId}`);
      setDraft((current) => ({ ...current, [key]: order[key] }));
    }
  };

  const processRoutePhoto = (photoId, file) => {
    if (!isRoutesVariant || photoId < 1 || photoId > 8 || !file) return;
    if (!file.type.startsWith('image/')) {
      toast.error('Selecione um arquivo de imagem válido');
      return;
    }

    const reader = new FileReader();

    reader.onload = (event) => {
      const img = new Image();

      img.onload = () => {
        const canvas = document.createElement('canvas');
        const MAX = 800;
        let width = img.width;
        let height = img.height;

        if (width > MAX || height > MAX) {
          if (width > height) {
            height = height * MAX / width;
            width = MAX;
          } else {
            width = width * MAX / height;
            height = MAX;
          }
        }

        canvas.width = width;
        canvas.height = height;
        canvas.getContext('2d').drawImage(img, 0, 0, width, height);

        savePhoto(photoId, canvas.toDataURL('image/jpeg', 0.7));
      };

      img.onerror = () => toast.error('Não foi possível processar a imagem');
      img.src = event.target.result;
    };

    reader.onerror = () => toast.error('Não foi possível ler o arquivo');
    reader.readAsDataURL(file);
  };

  const renderFields = (fields) => fields.map(([key, label, span, multiline]) => (
    <Field key={key} label={label} span={span} multiline={multiline} testId={`inline-${key}-${order.os_number}`} {...bind(key)} />
  ));

  return (
    <div className="mt-3 border-t border-dashed border-gray-200 pt-3" onClick={(e) => e.stopPropagation()} data-testid={`inline-editor-${order.os_number}`}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="inline-flex rounded-md bg-gray-100 p-0.5 text-xs" role="tablist">
          {(isRoutesVariant
            ? [['os', 'Dados da OS'], ['laudo', 'Dados para Laudo'], ['photos', 'Fotos']]
            : [['os', 'Dados da OS'], ['laudo', 'Dados para Laudo']]
          ).map(([k, l]) => (
            <button key={k} type="button" role="tab" onClick={() => setTab(k)} data-testid={`inline-tab-${k}-${order.os_number}`}
              className={`rounded px-3 py-1 font-medium transition-colors ${tab === k ? 'bg-white text-gray-900 shadow-sm' : 'text-gray-500 hover:text-gray-800'}`}>{l}</button>
          ))}
        </div>
        <div className="flex items-center gap-3 text-[11px] text-gray-400">
          {saving && <span className="flex items-center gap-1"><Loader2 className="h-3 w-3 animate-spin" />Salvando</span>}
          {!saving && saved && <span className="flex items-center gap-1 text-green-600"><Check className="h-3 w-3" />Salvo</span>}
          {!isRoutesVariant && (
            <button
              type="button"
              onClick={() => onOpenFull(order)}
              className="flex items-center gap-1 text-gray-500 hover:text-gray-900"
              data-testid={`inline-open-full-${order.os_number}`}
            >
              <Maximize2 className="h-3 w-3" />
              Abrir OS completa
            </button>
          )}
        </div>
      </div>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {tab === 'os' ? (
          <>
            <label className="flex flex-col gap-0.5">
              <span className="text-[10px] font-medium uppercase tracking-wide text-gray-400">Status</span>
              <select className={inputCls} value={draft.status || ''} data-testid={`inline-status-${order.os_number}`}
                onChange={(e) => { setDraft((d) => ({ ...d, status: e.target.value })); save('status', e.target.value); }}>
                {[...new Set([...(statuses || []), draft.status].filter(Boolean))].map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
            </label>
            {!isRoutesVariant && (
              <label className="flex flex-col gap-0.5">
                <span className="text-[10px] font-medium uppercase tracking-wide text-gray-400">Prioridade</span>
                <button type="button" data-testid={`inline-priority-${order.os_number}`}
                  onClick={() => { const v = !draft.priority; setDraft((d) => ({ ...d, priority: v })); save('priority', v); }}
                  className={`${inputCls} text-left font-medium ${draft.priority ? 'border-red-300 bg-red-50 text-red-700' : ''}`}>
                  {draft.priority ? 'PRIORITÁRIA' : 'Normal'}
                </button>
              </label>
            )}
            {renderFields(isRoutesVariant ? ROUTE_OS_FIELDS : OS_FIELDS)}
          </>
        ) : tab === 'laudo' ? (
          <>
            <label className="flex flex-col gap-0.5 sm:col-span-2">
              <span className="text-[10px] font-medium uppercase tracking-wide text-gray-400">Instalação Correta?</span>
              <select className={inputCls} value={draft.installation_correct || ''} data-testid={`inline-installation-${order.os_number}`}
                onChange={(e) => { setDraft((d) => ({ ...d, installation_correct: e.target.value })); save('installation_correct', e.target.value); }}>
                <option value="">Selecione...</option>
                {['SIM', 'NÃO', 'NÃO VERIFICADO'].map((v) => <option key={v} value={v}>{v}</option>)}
              </select>
            </label>
            {renderFields(LAUDO_FIELDS)}
            {!isRoutesVariant && (
              <p className="col-span-full text-[11px] text-gray-400">
                Fotos e assinatura ficam em “Abrir OS completa”.
              </p>
            )}
          </>
        ) : null}

        {isRoutesVariant && tab === 'photos' && (
          <div className="col-span-full grid grid-cols-2 gap-3 sm:grid-cols-4">
            {ROUTE_PHOTOS.map((photo) => {
              const key = `photo_${photo.id}`;
              const currentPhoto = draft[key];

              return (
                <div key={photo.id} className="min-w-0">
                  <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-gray-500">
                    Foto {photo.id} – {photo.label}
                  </div>

                  {currentPhoto ? (
                    <img
                      src={currentPhoto}
                      alt={`Foto ${photo.id} - ${photo.label}`}
                      className="h-28 w-full rounded-md border border-gray-200 bg-white object-cover"
                    />
                  ) : (
                    <div className="flex h-28 items-center justify-center rounded-md border border-dashed border-gray-300 bg-white text-xs text-gray-400">
                      Sem foto
                    </div>
                  )}

                  <label className="mt-2 block cursor-pointer rounded-md border border-gray-200 bg-white px-2 py-1.5 text-center text-xs font-medium text-gray-700 hover:bg-gray-50">
                    {currentPhoto ? 'Substituir foto' : 'Adicionar foto'}
                    <input
                      type="file"
                      accept="image/*"
                      className="hidden"
                      data-testid={`route-photo-input-${photo.id}-${order.os_number}`}
                      onChange={(event) => {
                        const file = event.target.files?.[0];
                        if (file) processRoutePhoto(photo.id, file);
                        event.target.value = '';
                      }}
                    />
                  </label>

                  {currentPhoto && (
                    <button
                      type="button"
                      className="mt-1 w-full rounded-md px-2 py-1 text-xs text-red-600 hover:bg-red-50"
                      data-testid={`route-photo-remove-${photo.id}-${order.os_number}`}
                      onClick={() => savePhoto(photo.id, null)}
                    >
                      Remover foto
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
};