import json
import re
import logging
import math
import os
import io
import copy
import pathlib
import time
import zipfile
import secrets
import xml.etree.ElementTree as ET
from collections import Counter
from django.utils import timezone
import anthropic
from xhtml2pdf import pisa
from .prompts import GUIA_ESTILO_ORQUESTAL
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login
from django.contrib.auth.forms import UserCreationForm
from django.http import JsonResponse, HttpResponse, StreamingHttpResponse, FileResponse, HttpResponseForbidden
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.db.models import Avg
from django.contrib import messages
from .models import Game, Score, Attempt, UserProfile, Achievement, UserAchievement, Piece, SheetMusic, Collection, Favorite, StudySession, SheetMusicProgress, DailyGoal, UserDailyGoal

logger = logging.getLogger(__name__)

def register(request):
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            UserProfile.objects.create(user=user)
            login(request, user)
            return redirect('dashboard')
    else:
        form = UserCreationForm()
    return render(request, 'registration/register.html', {'form': form})

def get_user_level_for_xp(xp):
    if xp < 100: return 1
    if xp < 250: return 2
    if xp < 500: return 3
    if xp < 800: return 4
    if xp < 1200: return 5
    if xp < 1700: return 6
    if xp < 2300: return 7
    if xp < 3000: return 8
    if xp < 4000: return 9
    return 10 + (xp - 4000) // 1000

def check_achievements(user):
    profile = user.profile
    scores = Score.objects.filter(user=user)
    
    total_correct = sum(s.correct_answers for s in scores)
    total_answers = sum(s.total_answers for s in scores)
    
    def unlock(slug):
        try:
            ach = Achievement.objects.get(slug=slug)
            UserAchievement.objects.get_or_create(user=user, achievement=ach)
        except Achievement.DoesNotExist:
            pass

    if total_answers >= 1:
        unlock('primer-paso')
    if total_correct >= 10:
        unlock('10-correctas')
    if profile.max_daily_streak >= 7:
        unlock('constancia')

    for score in scores:
        if score.correct_answers >= 20:
            unlock('velocista')
        if score.game.slug == 'notas' and score.total_answers >= 50 and score.accuracy >= 80:
            unlock('maestro-notas')
        if score.game.slug == 'intervalos' and score.total_answers >= 50 and score.accuracy >= 75:
            unlock('explorador-intervalos')
        if score.game.slug == 'intervalos-auditivos' and score.total_answers >= 50 and score.accuracy >= 70:
            unlock('oido-entrenado')

def get_user_progress(user):
    games = Game.objects.all().order_by('order')
    progress = []
    
    for game in games:
        score, _ = Score.objects.get_or_create(user=user, game=game)
        
        completed = False
        if score.total_answers >= game.recommended_attempts:
            if score.total_answers > 0 and score.accuracy >= game.recommended_accuracy:
                completed = True
                
        progress.append({
            'game': game,
            'url_name': f"trainer_{game.slug.replace('-', '_')}",
            'score': score,
            'unlocked': True,  # Everyone is unlocked now
            'completed': completed,
            'accuracy': score.accuracy
        })
        
    return progress

# restrict_if_locked is no longer used, but let's just delete its body or references.

@login_required
def dashboard(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    
    today = timezone.localdate()
    if profile.last_active_date:
        delta = (today - profile.last_active_date).days
        if delta > 1:
            profile.current_daily_streak = 0
            profile.save()
            
    today = timezone.now().date()
    profile, created = UserProfile.objects.get_or_create(user=request.user)
    
    # Check current daily goal
    today = timezone.now().date()
    today_goals = UserDailyGoal.objects.filter(user=request.user, date=today)
    
    # 1. Update personal records on load just in case
    from .services import update_personal_records, get_weekly_summary, get_study_recommendations
    update_personal_records(request.user)
    
    # 2. Get recommendations and weekly summary
    recommendations = get_study_recommendations(request.user)
    weekly_summary = get_weekly_summary(request.user)
    
    # 3. GitHub Calendar Data
    from .models import StudySession
    import datetime
    from django.db.models import Sum
    one_year_ago = today - datetime.timedelta(days=365)
    sessions = StudySession.objects.filter(user=request.user, date__gte=one_year_ago).values('date__date').annotate(
        duration=Sum('duration_seconds')
    )
    # Create dict mapping 'YYYY-MM-DD' to duration in minutes
    calendar_data = {
        s['date__date'].strftime('%Y-%m-%d'): s['duration'] // 60
        for s in sessions
    }

    # 4. "En el atril" -- último proyecto practicado, para el panel de bienvenida
    #    (rediseño "Gabinete de estudio"). MusicalProject ya trackea compás/tempo
    #    actuales (mismo dato que usa proyecto_detail.html) -- no hace falta un
    #    modelo nuevo, solo tomar el más reciente por last_practice.
    from .models import MusicalProject
    atril = MusicalProject.objects.filter(user=request.user).select_related('sheet_music').order_by('-last_practice').first()

    # 5. Barras de habilidad del panel -- reusa get_user_progress() (ya calcula
    #    accuracy por Game) y toma 3 juegos representativos de las tres familias
    #    del entrenador (lectura / oído / ritmo), en vez de inventar una métrica
    #    nueva.
    habilidades_slugs = ['lectura-musical', 'intervalos-auditivos', 'tiempos-fuertes-debiles']
    progreso_por_slug = {p['game'].slug: p for p in get_user_progress(request.user)}
    habilidades = [progreso_por_slug[slug] for slug in habilidades_slugs if slug in progreso_por_slug]

    # 6. Destacado de Cursos junto al de Director de Estudio en el panel.
    # Mismo filtro (ninguno por idioma) que cursos_list -- ver el comentario ahí:
    # el contenido bilingüe vive dentro de cada bloque, no en Cursos separados.
    from .models import Curso
    cursos_disponibles_count = Curso.objects.filter(activo=True).count()

    context = {
        'profile': profile,
        'today_goals': today_goals,
        'recommendations': recommendations,
        'weekly_summary': weekly_summary,
        'calendar_data': json.dumps(calendar_data),
        'atril': atril,
        'habilidades': habilidades,
        'cursos_disponibles_count': cursos_disponibles_count,
    }
    return render(request, 'trainer/dashboard.html', context)

@login_required
def perfil(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    achievements = Achievement.objects.all()
    unlocked_slugs = UserAchievement.objects.filter(user=request.user).values_list('achievement__slug', flat=True)
    
    all_achievements = []
    for a in achievements:
        all_achievements.append({
            'obj': a,
            'unlocked': a.slug in unlocked_slugs
        })
        
    scores = Score.objects.filter(user=request.user)
    total_ans = sum(s.total_answers for s in scores)
    total_corr = sum(s.correct_answers for s in scores)
    global_acc = round((total_corr / total_ans) * 100) if total_ans > 0 else 0
    
    # Study Sessions
    study_sessions = StudySession.objects.filter(user=request.user)
    total_study_seconds = sum(s.duration_seconds for s in study_sessions)
    total_study_minutes = total_study_seconds // 60

    # Goals
    today = timezone.now().date()
    today_goals = UserDailyGoal.objects.filter(user=request.user, date=today)
    
    context = {
        'profile': profile,
        'achievements': all_achievements,
        'global_acc': global_acc,
        'total_answers': total_ans,
        'total_study_minutes': total_study_minutes,
        'today_goals': today_goals,
    }
    return render(request, 'trainer/perfil.html', context)

@login_required
def entrenador_index(request):
    progress = get_user_progress(request.user)
    return render(request, 'trainer/entrenador_index.html', {'progress': progress})

@login_required
def trainer_notas(request):
    game = get_object_or_404(Game, slug='notas')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    context = {'game': game, 'score': score}
    return render(request, 'trainer/trainer_notas.html', context)

@login_required
def trainer_intervalos(request):
    game = get_object_or_404(Game, slug='intervalos')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    context = {'game': game, 'score': score}
    return render(request, 'trainer/trainer_intervalos.html', context)

def parse_interval_size(presented_question):
    if '-' not in presented_question:
        return presented_question
    try:
        n1, n2 = presented_question.split('-')
        scale = ['c', 'd', 'e', 'f', 'g', 'a', 'b']
        c1, oct1 = n1.split('/')
        c2, oct2 = n2.split('/')
        idx1 = scale.index(c1) + int(oct1) * 7
        idx2 = scale.index(c2) + int(oct2) * 7
        dist = abs(idx2 - idx1) + 1
        interval_names = {
            2: "Segunda", 3: "Tercera", 4: "Cuarta", 
            5: "Quinta", 6: "Sexta", 7: "Séptima", 8: "Octava"
        }
        return interval_names.get(dist, f"{dist}a")
    except Exception:
        return presented_question

def get_game_stats(user, game):
    attempts = Attempt.objects.filter(user=user, game=game)
    total_answers = attempts.count()
    correct_answers = attempts.filter(is_correct=True).count()
    incorrect_answers = total_answers - correct_answers
    
    avg_time_ms = attempts.aggregate(Avg('response_time_ms'))['response_time_ms__avg']
    avg_time = round(avg_time_ms / 1000, 2) if avg_time_ms else 0
    
    stats = {}
    for attempt in attempts:
        q_name = parse_interval_size(attempt.presented_question)
        if q_name not in stats:
            stats[q_name] = {'total': 0, 'correct': 0}
        stats[q_name]['total'] += 1
        if attempt.is_correct:
            stats[q_name]['correct'] += 1
            
    hardest = []
    for q_name, s in stats.items():
        total = s['total']
        correct = s['correct']
        incorrect = total - correct
        accuracy = (correct / total) * 100 if total > 0 else 0
        if total >= 3:
            hardest.append({
                'interval': q_name,
                'accuracy': round(accuracy),
                'incorrect': incorrect
            })
            
    hardest = sorted(hardest, key=lambda x: (x['accuracy'], -x['incorrect']))[:3]
    
    return {
        'incorrect_answers': incorrect_answers,
        'avg_time': avg_time,
        'hardest': hardest
    }

@login_required
def trainer_intervalos_auditivos(request):
    game = get_object_or_404(Game, slug='intervalos-auditivos')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time'],
        'hardest': stats_data['hardest'],
    }
    return render(request, 'trainer/trainer_intervalos_auditivos.html', context)

@login_required
def trainer_dictado_melodico(request):
    game = get_object_or_404(Game, slug='dictado-melodico')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time'],
        'hardest': stats_data['hardest'],
    }
    return render(request, 'trainer/trainer_dictado_melodico.html', context)

@login_required
def trainer_lectura_musical(request):
    game = get_object_or_404(Game, slug='lectura-musical')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    pieces = Piece.objects.all().order_by('difficulty')
    level = request.GET.get('level', 1)
    try:
        level = int(level)
    except ValueError:
        level = 1
        
    piece = pieces.filter(difficulty=level).first()
    if not piece:
        piece = pieces.first()
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time'],
        'hardest': stats_data['hardest'],
        'pieces': pieces,
        'piece': piece,
        'current_level': level
    }
    return render(request, 'trainer/trainer_lectura_musical.html', context)

@login_required
def trainer_tiempos_fuertes_debiles(request):
    game = get_object_or_404(Game, slug='tiempos-fuertes-debiles')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time']
    }
    return render(request, 'trainer/trainer_tiempos_fuertes.html', context)

@login_required
def trainer_sincopas_contratiempos(request):
    game = get_object_or_404(Game, slug='sincopas-contratiempos')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time']
    }
    return render(request, 'trainer/trainer_sincopas.html', context)

@login_required
def trainer_reconocimiento_acordes(request):
    game = get_object_or_404(Game, slug='reconocimiento-acordes')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time']
    }
    return render(request, 'trainer/trainer_acordes.html', context)

@login_required
def trainer_analisis_progresiones(request):
    game = get_object_or_404(Game, slug='analisis-progresiones')
    score, _ = Score.objects.get_or_create(user=request.user, game=game)
    stats_data = get_game_stats(request.user, game)
    
    context = {
        'game': game,
        'score': score,
        'incorrect_answers': stats_data['incorrect_answers'],
        'avg_time': stats_data['avg_time']
    }
    return render(request, 'trainer/trainer_progresiones.html', context)

import music21
import bisect

ORQUESTACION_TOOL = {
    "name": "reportar_analisis_orquestal",
    "description": "Registra el análisis de orquestación estructurado por bloques de compases de una partitura.",
    "input_schema": {
        "type": "object",
        "properties": {
            "resumen_general": {
                "type": "string",
                "description": "Resumen general del estilo, textura y distribución orquestal de la obra completa, en prosa exclusivamente. No incluyas datos estructurados, comillas escapadas, ni una copia o fragmento del contenido de bloques o resumen_por_instrumento — cada campo del schema es independiente, no dupliques información entre ellos."
            },
            "bloques": {
                "type": "array",
                "description": "Bloques secuenciales de compases que cubren toda la extensión de la obra.",
                "items": {
                    "type": "object",
                    "properties": {
                        "rango_compases": {
                            "type": "string",
                            "description": "Rango de compases que cubre este bloque (ej. '1-8')."
                        },
                        "analisis_cuerdas": {
                            "type": "string",
                            "description": "Análisis del plano de cuerdas en este bloque: registro, densidad, articulación."
                        },
                        "analisis_maderas": {
                            "type": "string",
                            "description": "Análisis del plano de maderas en este bloque."
                        },
                        "analisis_metales_percusion": {
                            "type": "string",
                            "description": "Análisis de metales y percusión en este bloque, si aplica."
                        },
                        "analisis_balance_y_fango": {
                            "type": "string",
                            "description": "Análisis del balance general, densidad armónica e interacción de tutti; dónde aparece empastamiento o fango tímbrico."
                        },
                        "solucion_prosa": {
                            "type": "string",
                            "description": "Solución orquestal en prosa, integrando los hallazgos del bloque."
                        },
                        "ediciones_sugeridas": {
                            "type": "array",
                            "description": "Instrucciones cortas de edición concretas para este bloque.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "compases": {"type": "string", "description": "Compás o rango de compases al que aplica la edición."},
                                    "parte": {"type": "string", "description": "Nombre exacto del instrumento tal como aparece en la partitura (partName de music21) — no traducir ni parafrasear, debe poder buscarse literalmente en el archivo original."},
                                    "accion": {"type": "string", "description": "Acción de edición corta (ej. 'transponer', 'redistribuir voz', 'ajustar dinámica', 'repartir con otro instrumento', 'agregar respiración')."},
                                    "detalle": {"type": "string", "description": "Detalle concreto de la acción, en prosa."},
                                    "compas_desde": {"type": "integer", "description": "Primer compás (inclusive, número entero) al que aplica la edición."},
                                    "compas_hasta": {"type": "integer", "description": "Último compás (inclusive, número entero) al que aplica la edición."},
                                    "accion_tipo": {
                                        "type": ["string", "null"],
                                        "enum": ["transponer_octava", "silenciar", None],
                                        "description": "Tipo de acción mecánicamente ejecutable sobre la partitura original, o null si la sugerencia no encaja en ninguna de las dos (ej. 'redistribuir voz', 'agregar contramelodía') — esas quedan solo con el texto de detalle, sin pentagrama comparado."
                                    },
                                    "direccion": {
                                        "type": ["string", "null"],
                                        "enum": ["arriba", "abajo", None],
                                        "description": "Solo si accion_tipo es 'transponer_octava': dirección de la transposición. Null en cualquier otro caso."
                                    }
                                },
                                "required": ["compases", "parte", "accion", "detalle", "compas_desde", "compas_hasta", "accion_tipo", "direccion"],
                                "additionalProperties": False
                            }
                        },
                        "duplicaciones_citadas": {
                            "type": "array",
                            "description": "Cada entrada respalda una afirmación de duplicación/doblaje/unísono/octava hecha con la palabra 'verificado' (o variante) en el texto de este bloque. Tiene que coincidir con una entrada real de duplicaciones_verificadas para ese rango. Si el bloque no afirma ninguna duplicación como verificada, este array queda vacío.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "parte_a": {"type": "string", "description": "Nombre exacto de la primera parte, igual que en duplicaciones_verificadas."},
                                    "parte_b": {"type": "string", "description": "Nombre exacto de la segunda parte, igual que en duplicaciones_verificadas."},
                                    "compas_desde": {"type": "integer"},
                                    "compas_hasta": {"type": "integer"},
                                    "tipo": {"type": "string", "enum": ["unísono", "octava", "intervalo_fijo"]}
                                },
                                "required": ["parte_a", "parte_b", "compas_desde", "compas_hasta", "tipo"],
                                "additionalProperties": False
                            }
                        },
                        "alertas_ejecucion_citadas": {
                            "type": "array",
                            "description": "Cada entrada respalda una afirmación sobre resistencia/aire, velocidad/densidad rítmica, un salto melódico, o dinámica en registro extremo hecha en el texto de este bloque. Tiene que coincidir con una entrada real de alertas_ejecucion_verificadas (mismo instrumento, tipo, y rango de compases). Si el bloque no hace ninguna de estas afirmaciones, este array queda vacío.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "instrumento": {"type": "string", "description": "Nombre exacto del instrumento, igual que en alertas_ejecucion_verificadas."},
                                    "compas_desde": {"type": "integer"},
                                    "compas_hasta": {"type": "integer"},
                                    "tipo": {"type": "string", "enum": ["tiempo_aire", "salto_melodico", "cruce_dinamica_registro", "densidad_ritmica"]},
                                    "nivel": {
                                        "type": ["string", "null"],
                                        "enum": ["aviso", "critico", None],
                                        "description": "El nivel (aviso o crítico) que la entrada real de alertas_ejecucion_verificadas que estás citando tiene en el campo 'nivel' -- copiá ese valor tal cual, nunca lo inventes ni lo infieras del texto. Solo tiempo_aire tiene nivel hoy; null para los demás tipos."
                                    }
                                },
                                "required": ["instrumento", "compas_desde", "compas_hasta", "tipo", "nivel"],
                                "additionalProperties": False
                            }
                        }
                    },
                    "required": [
                        "rango_compases",
                        "analisis_cuerdas",
                        "analisis_maderas",
                        "analisis_metales_percusion",
                        "analisis_balance_y_fango",
                        "solucion_prosa",
                        "ediciones_sugeridas",
                        "duplicaciones_citadas",
                        "alertas_ejecucion_citadas"
                    ],
                    "additionalProperties": False
                }
            },
            "resumen_por_instrumento": {
                "type": "array",
                "description": "Comentario cualitativo breve por instrumento — nunca repitas ni derives cifras de estadisticas_por_instrumento (ámbito, notas totales, compases de silencio, nota más frecuente); esos números ya se muestran aparte, directamente desde el dato real.",
                "items": {
                    "type": "object",
                    "properties": {
                        "instrumento": {"type": "string", "description": "Nombre del instrumento/parte."},
                        "descripcion": {"type": "string", "description": "Comentario cualitativo breve sobre el rol/tratamiento de ese instrumento en la obra (ej. 'sostiene la armonía en registro grave, con poca actividad melódica propia') — en prosa, sin ningún número, cifra, ámbito con notas concretas, ni cantidad de compases."}
                    },
                    "required": ["instrumento", "descripcion"],
                    "additionalProperties": False
                }
            }
        },
        "required": ["resumen_general", "bloques", "resumen_por_instrumento"],
        "additionalProperties": False
    }
}

NOMBRES_SOLFEO = {'C': 'Do', 'D': 'Re', 'E': 'Mi', 'F': 'Fa', 'G': 'Sol', 'A': 'La', 'B': 'Si'}

# music21 representa las alteraciones con '#'/'##' (sostenido/doble sostenido) y
# '-'/'--' (bemol/doble bemol) antes de la octava (ej. 'B-3', 'C##4') -- se muestran
# siempre con el símbolo musical real, nunca con el guion/almohadilla crudo de music21.
SIMBOLOS_ALTERACION = {'##': '\U0001D12A', '#': '♯', '-': '♭', '--': '\U0001D12B'}
# La octava es OPCIONAL -- music21.pitch.Pitch.name (la CLASE de altura, ej.
# 'C', 'B-', sin número) no lleva octava, a diferencia de .nameWithOctave
# ('C4', 'B-3'). Bug real confirmado (punto D del reporte de bugs): antes la
# octava era obligatoria en el patrón, así que "nota_mas_frecuente" (que se
# calcula a partir de .name, sin octava, ver calcular_estadisticas_parte en
# views.py) nunca matcheaba y _a_solfeo devolvía la letra cruda sin
# convertir ("C"/"B-" en vez de "Do"/"Si♭") -- "Más frecuente" en el panel/
# PDF mezclaba letras con el resto del informe en solfeo.
PATRON_PITCH_CON_OCTAVA = re.compile(r'^([A-G])(#{1,2}|-{1,2})?(-?\d+)?$')

def _a_solfeo(nombre_pitch):
    """Convierte un nombre de music21 (ej. 'C#4', 'B-3', o sin octava: 'C#',
    'B-') a la notación de nota que corresponde al idioma activo de la
    request: solfeo español ('Do♯4', 'Si♭3') o, en inglés, el nombre de
    letra ('C♯4', 'B♭3' -- mismo criterio que la notación C/D/E/F/G/A/B ya
    usada en los Trainings), en ambos casos con el símbolo real de
    alteración en vez del guion/almohadilla crudo de music21."""
    from django.utils.translation import get_language
    m = PATRON_PITCH_CON_OCTAVA.match(nombre_pitch)
    if not m:
        return nombre_pitch
    letra, alteracion, octava = m.groups()
    simbolo = SIMBOLOS_ALTERACION.get(alteracion, '')
    octava = octava or ''
    if get_language() == 'en':
        return letra + simbolo + octava
    return NOMBRES_SOLFEO.get(letra, letra) + simbolo + octava

def calcular_estadisticas_parte(part, canonico=None, intervalo_real=None):
    """
    Calcula de forma determinística (sin IA) estadísticas objetivas de una parte:
    ámbito realmente tocado, total de notas, compases de silencio total, y la
    clase de altura más frecuente.

    PUNTO 2 del reporte de bugs: el ámbito y la nota más frecuente se muestran
    en SONIDO REAL (ver metricas_ejecucion.pitch_a_sonando), nunca escritos --
    `canonico` (el instrumento ya resuelto para esta parte) determina la
    transposición real a aplicar. Sin `canonico` (o sin transposición
    conocida), se muestran tal cual están escritos.

    PUNTO G del reporte de bugs: `intervalo_real` (el `.transposition` real ya
    resuelto por metricas_ejecucion.resolver_instrumento desde el propio
    archivo) tiene prioridad sobre la tabla/override de `canonico` -- ver el
    comentario grande en metricas_ejecucion.py.
    """
    all_pitches = []
    total_notas = 0
    for element in part.recurse().notes:
        if isinstance(element, music21.note.Note):
            all_pitches.append(element.pitch)
            total_notas += 1
        elif isinstance(element, music21.chord.Chord):
            all_pitches.extend(element.pitches)
            total_notas += len(element.pitches)

    measures = part.getElementsByClass(music21.stream.Measure)
    compases_silencio = sum(1 for m in measures if len(m.recurse().notes) == 0)

    from django.utils.translation import gettext as _

    if all_pitches:
        pitches_sonando = [pitch_a_sonando(p, canonico, intervalo_real) for p in all_pitches]
        pitch_min = min(pitches_sonando, key=lambda p: p.ps)
        pitch_max = max(pitches_sonando, key=lambda p: p.ps)
        ambito = _("%(min)s a %(max)s (sonido real)") % {'min': _a_solfeo(pitch_min.nameWithOctave), 'max': _a_solfeo(pitch_max.nameWithOctave)}
        ambito_min_ps = pitch_min.ps
        ambito_max_ps = pitch_max.ps
        clase_mas_frecuente = Counter(p.name for p in pitches_sonando).most_common(1)[0][0]
        nota_mas_frecuente = _a_solfeo(clase_mas_frecuente)
    else:
        ambito = _("Sin notas")
        ambito_min_ps = None
        ambito_max_ps = None
        nota_mas_frecuente = "N/A"

    return {
        'ambito': ambito,
        'ambito_min_ps': ambito_min_ps,
        'ambito_max_ps': ambito_max_ps,
        'total_notas': total_notas,
        'compases_silencio': compases_silencio,
        'nota_mas_frecuente': nota_mas_frecuente,
    }


# RANGOS_COMODOS/SINONIMOS_INSTRUMENTOS/_buscar_rango_comodo/_serializar_rangos_comodos
# viven en models.py (InstrumentoHabilitadoOrquestacion.clave_rango los necesita como
# `choices=` en tiempo de definición de clase) -- ver el comentario ahí. Se importan acá
# tal cual, mismo contenido y comportamiento de siempre.
from .models import RANGOS_COMODOS, _buscar_rango_comodo, _serializar_rangos_comodos
from .metricas_ejecucion import rango_comodo_sonando, pitch_a_sonando, resolver_instrumento


def evaluar_viabilidad_instrumental(part_name, part):
    """
    Compara (con music21, sin IA) el ámbito realmente tocado por una parte contra un
    rango cómodo/práctico de referencia. Si el instrumento no matchea ninguna entrada
    conocida de RANGOS_COMODOS, no genera alertas — mejor ninguna alerta que una mal
    atribuida a un instrumento equivocado.

    PUNTO 2 del reporte de bugs sobre "Flauta exagerada": espacio de alturas
    ÚNICO, sonido real -- _buscar_rango_comodo da el rango en ESCRITO (ver su
    docstring en models.py); acá se convierte a sonando con
    rango_comodo_sonando() y cada nota candidata de la parte también se
    transpone a sonando con pitch_a_sonando() antes de comparar. Sin esto,
    un Piccolo escrito en Fa4 (perfectamente cómodo) disparaba una alerta de
    "excede el registro grave" real, porque Fa4 escrito se comparaba contra
    un rango que además estaba mal cargado en sonando.

    PUNTO G del reporte de bugs: si el archivo ya trae su propia transposición
    (part.getInstrument().transposition, ej. un <transpose> real de MusicXML
    para Glockenspiel/Xilófono/Celesta), esa es la fuente de verdad -- tiene
    prioridad sobre TRANSPOSICION_ESCRITO_A_SONANDO (ver el comentario grande
    en metricas_ejecucion.py), nunca se aplican las dos a la vez.
    """
    from django.utils.translation import gettext as _

    resuelto = _buscar_rango_comodo(part_name)
    if resuelto is None:
        return []
    canonico, _rango_escrito = resuelto
    try:
        intervalo_real = part.getInstrument().transposition
    except Exception:
        intervalo_real = None
    rango = rango_comodo_sonando(canonico, intervalo_real)

    comodo_min = music21.pitch.Pitch(rango[0]).ps
    comodo_max = music21.pitch.Pitch(rango[1]).ps
    margen = 2  # semitonos de margen para considerar que una nota "roza" el límite
    nombre_min = _a_solfeo(music21.pitch.Pitch(rango[0]).nameWithOctave)
    nombre_max = _a_solfeo(music21.pitch.Pitch(rango[1]).nameWithOctave)

    candidatas_agudas = []
    candidatas_graves = []
    for m in part.getElementsByClass(music21.stream.Measure):
        for element in m.recurse().notes:
            pitches = element.pitches if isinstance(element, music21.chord.Chord) else [element.pitch]
            for p_escrito in pitches:
                p = pitch_a_sonando(p_escrito, canonico, intervalo_real)
                if p.ps > comodo_max - margen:
                    candidatas_agudas.append((p.ps, m.number, p))
                if p.ps < comodo_min + margen:
                    candidatas_graves.append((p.ps, m.number, p))

    alertas = []
    if candidatas_agudas:
        ps, compas, p = max(candidatas_agudas, key=lambda t: t[0])
        severidad = 'excede' if ps > comodo_max else 'roza'
        nota = _a_solfeo(p.nameWithOctave)
        if severidad == 'excede':
            mensaje = _("Atención: %(instrumento)s excede el registro agudo cómodo en sonido real (%(nombre_min)s a %(nombre_max)s) alcanzando %(nota)s en el compás %(compas)s.")
        else:
            mensaje = _("Atención: %(instrumento)s roza el registro agudo cómodo en sonido real (%(nombre_min)s a %(nombre_max)s) alcanzando %(nota)s en el compás %(compas)s.")
        alertas.append({
            'instrumento': part_name,
            'compas': compas,
            'nota': nota,
            'severidad': severidad,
            'mensaje': mensaje % {
                'instrumento': part_name, 'nombre_min': nombre_min, 'nombre_max': nombre_max,
                'nota': nota, 'compas': compas,
            }
        })
    if candidatas_graves:
        ps, compas, p = min(candidatas_graves, key=lambda t: t[0])
        severidad = 'excede' if ps < comodo_min else 'roza'
        nota = _a_solfeo(p.nameWithOctave)
        if severidad == 'excede':
            mensaje = _("Atención: %(instrumento)s excede el registro grave cómodo en sonido real (%(nombre_min)s a %(nombre_max)s) descendiendo a %(nota)s en el compás %(compas)s.")
        else:
            mensaje = _("Atención: %(instrumento)s roza el registro grave cómodo en sonido real (%(nombre_min)s a %(nombre_max)s) descendiendo a %(nota)s en el compás %(compas)s.")
        alertas.append({
            'instrumento': part_name,
            'compas': compas,
            'nota': nota,
            'severidad': severidad,
            'mensaje': mensaje % {
                'instrumento': part_name, 'nombre_min': nombre_min, 'nombre_max': nombre_max,
                'nota': nota, 'compas': compas,
            }
        })
    return alertas


def calcular_densidad_por_compas(parts):
    """
    Para cada compás de la obra, cuenta cuántos instrumentos tienen al menos una nota
    sonando (silencios no cuentan). Determinístico con music21, sin IA.
    """
    todos_los_compases = set()
    activos_por_compas = {}

    for part in parts:
        for m in part.getElementsByClass(music21.stream.Measure):
            todos_los_compases.add(m.number)
            if len(m.recurse().notes) > 0:
                activos_por_compas[m.number] = activos_por_compas.get(m.number, 0) + 1

    total_instrumentos = len(parts)
    return [
        {'compas': n, 'instrumentos_activos': activos_por_compas.get(n, 0), 'total_instrumentos': total_instrumentos}
        for n in sorted(todos_los_compases)
    ]


def _eventos_sonantes_por_compas(part, canonico=None, intervalo_real=None):
    """
    Para una parte, arma {compás: [altura1, altura2, ...]} — la secuencia de alturas
    EN SONIDO REAL (ver punto 2 del reporte de bugs: "espacio de alturas único"),
    en orden de ataque, ignorando silencios. En acordes se usa la nota más aguda
    como altura representativa del ataque.

    `canonico`: el instrumento canónico de RANGOS_COMODOS ya resuelto para esta
    parte (ver metricas_ejecucion.resolver_instrumento) -- determina la
    transposición real escrito->sonando a aplicar (pitch_a_sonando). Sin esto
    (o con un canónico no reconocido), las alturas quedan en escrito sin
    convertir -- bug real confirmado: Piccolo y Flauta con las MISMAS notas
    escritas se clasificaban como "unísono", cuando en realidad SUENA una
    octava (el piccolo transpone +12). `intervalo_real` (PUNTO G): si el
    archivo ya trae su propia transposición, tiene prioridad sobre la tabla
    de `canonico` -- ver el comentario grande en metricas_ejecucion.py.

    La percusión sin altura definida (music21.note.Unpitched — caja, bombo, platillo, etc.)
    se ignora igual que los silencios: no tiene .pitch, y no puede compararse por altura
    con ninguna otra parte, así que simplemente no genera evento sonante. Esa ausencia total
    de eventos ya alcanza para que ningún par con esa parte produzca una entrada de
    duplicación, sin necesidad de lógica especial adicional en la comparación.
    """
    resultado = {}
    for m in part.getElementsByClass(music21.stream.Measure):
        eventos = []
        for el in m.recurse().notes:
            if isinstance(el, music21.chord.Chord):
                if el.pitches:
                    eventos.append(pitch_a_sonando(max(el.pitches, key=lambda p: p.ps), canonico, intervalo_real).ps)
            elif isinstance(el, music21.note.Note):
                eventos.append(pitch_a_sonando(el.pitch, canonico, intervalo_real).ps)
            # music21.note.Unpitched (percusión sin altura) y cualquier otro tipo
            # inesperado se ignoran deliberadamente: no aportan una altura comparable.
        if eventos:
            resultado[m.number] = eventos
    return resultado


def _clasificar_relacion(eventos_a, eventos_b):
    """
    Compara dos secuencias de alturas (mismo compás, un par de partes) alineadas por
    orden de ataque. Si la cantidad de ataques difiere, no puede ser doblaje real (el
    doblaje implica el mismo ritmo, no solo las mismas alturas) — se clasifica directo
    como 'sin_relacion' sin intentar un matcheo parcial.
    """
    if len(eventos_a) != len(eventos_b):
        return 'sin_relacion'
    intervalos = [b - a for a, b in zip(eventos_a, eventos_b)]
    primero = intervalos[0]
    if not all(abs(iv - primero) < 0.001 for iv in intervalos):
        return 'sin_relacion'
    if abs(primero) < 0.001:
        return 'unísono'
    if abs(primero % 12) < 0.001:
        return 'octava'
    return 'intervalo_fijo'


def detectar_duplicaciones_verificadas(parts, nombres=None):
    """
    Calcula (con music21, sin IA) qué pares de partes comparten literalmente las mismas
    alturas (o las mismas a distancia de octava, o a intervalo fijo) en cada compás de la
    obra, agrupando en rangos contiguos de compases donde la relación se mantiene. Es un
    reemplazo determinístico de la detección de doblaje que antes dependía de la lectura
    del modelo de IA — ahora ese cálculo ya viene hecho y verificado.

    PUNTO 2 del reporte de bugs: compara en SONIDO REAL -- cada parte se resuelve a
    su instrumento canónico (mismo resolver que metricas_ejecucion.calcular_metricas_de_parte)
    para transponer sus alturas antes de clasificar la relación (ver
    _eventos_sonantes_por_compas). `nombres`, si se pasa, son los nombres YA
    desambiguados de las partes (ver views._desambiguar_nombres_partes) -- sin
    esto, dos partes con el mismo partName (ej. dos "Trumpet") salían con la
    MISMA etiqueta en el resultado, aunque adentro de la función sí se las
    distinguía correctamente por índice.
    """
    parts = list(parts)
    if nombres is None:
        nombres = [p.partName or f"Parte {i+1}" for i, p in enumerate(parts)]
    else:
        nombres = list(nombres)
    resueltos = [resolver_instrumento(p, n) for p, n in zip(parts, nombres)]
    canonicos = [r[0] for r in resueltos]
    intervalos_reales = [r[2] for r in resueltos]
    eventos_por_parte = [
        _eventos_sonantes_por_compas(p, c, iv) for p, c, iv in zip(parts, canonicos, intervalos_reales)
    ]

    duplicaciones = []
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            eventos_a, eventos_b = eventos_por_parte[i], eventos_por_parte[j]
            compases_comunes = sorted(set(eventos_a.keys()) & set(eventos_b.keys()))

            tipo_actual = None
            desde = None
            compas_previo = None
            for c in compases_comunes:
                tipo = _clasificar_relacion(eventos_a[c], eventos_b[c])

                if tipo == 'sin_relacion':
                    if tipo_actual:
                        duplicaciones.append({
                            'parte_a': nombres[i], 'parte_b': nombres[j],
                            'compas_desde': desde, 'compas_hasta': compas_previo, 'tipo': tipo_actual,
                        })
                    tipo_actual = None
                    compas_previo = c
                    continue

                if tipo == tipo_actual and compas_previo is not None and c == compas_previo + 1:
                    compas_previo = c
                    continue

                if tipo_actual:
                    duplicaciones.append({
                        'parte_a': nombres[i], 'parte_b': nombres[j],
                        'compas_desde': desde, 'compas_hasta': compas_previo, 'tipo': tipo_actual,
                    })
                tipo_actual = tipo
                desde = c
                compas_previo = c

            if tipo_actual:
                duplicaciones.append({
                    'parte_a': nombres[i], 'parte_b': nombres[j],
                    'compas_desde': desde, 'compas_hasta': compas_previo, 'tipo': tipo_actual,
                })

    return duplicaciones


CONTEXTO_COMPASES = 2  # compases de contexto a mostrar antes/después del rango editado

# Mismo valor que --editado en templates/base.html (rediseño "Sala de conciertos") --
# tiene que leerse como "nota modificada", no como un rojo de error genérico. No hay
# forma de que Python lea la variable CSS, así que el valor se mantiene sincronizado
# a mano entre los dos lugares.
COLOR_NOTA_EDITADA = '#c9433f'


def generar_fragmento_comparado(part, compas_desde, compas_hasta, accion_tipo, direccion, min_compas, max_compas):
    """
    Extrae (con music21, sin IA) el fragmento de compases [compas_desde, compas_hasta] de una
    parte ya parseada, ampliado con CONTEXTO_COMPASES compases antes y después (recortado a los
    límites reales de la parte), genera una copia con la transformación mecánica aplicada
    únicamente en el rango original de la edición — el contexto queda idéntico en ambos
    pentagramas — y devuelve ambos fragmentos como MusicXML (string) para que el frontend los
    renderice con OSMD.

    Solo 'transponer_octava' genera pentagrama comparado: comparar contra compases de silencio
    (accion_tipo='silenciar') no aporta nada visualmente, así que esa acción quedó fuera de este
    camino — sigue siendo una sugerencia válida, pero solo como texto en prosa.
    """
    desde_ancho = max(compas_desde - CONTEXTO_COMPASES, min_compas)
    hasta_ancho = min(compas_hasta + CONTEXTO_COMPASES, max_compas)

    fragmento_original = part.measures(desde_ancho, hasta_ancho)
    fragmento_editado = copy.deepcopy(fragmento_original)

    semitonos = 12 if direccion == 'arriba' else -12
    for m in fragmento_editado.getElementsByClass(music21.stream.Measure):
        if compas_desde <= m.number <= compas_hasta:
            m.transpose(semitonos, inPlace=True)
            # Notas realmente tocadas por la edición, en rojo — los compases de contexto
            # quedan sin colorear porque no cambiaron.
            for elemento in m.recurse().notes:
                elemento.style.color = COLOR_NOTA_EDITADA

    exporter_original = music21.musicxml.m21ToXml.GeneralObjectExporter(fragmento_original)
    exporter_editado = music21.musicxml.m21ToXml.GeneralObjectExporter(fragmento_editado)
    return (
        exporter_original.parse().decode('utf-8'),
        exporter_editado.parse().decode('utf-8'),
        (desde_ancho, hasta_ancho),
    )

def _parsear_score_descifrado(score_file_field):
    """
    Lee un FileField (el Storage lo descifra automáticamente vía .open()) y lo parsea
    con music21 completamente en memoria, sin volcar el contenido descifrado a disco
    ni siquiera transitoriamente. Soporta los 3 formatos que acepta el analizador.
    """
    with score_file_field.open('rb') as f:
        contenido = f.read()

    extension = pathlib.Path(score_file_field.name).suffix.lower()

    if extension == '.mxl':
        with zipfile.ZipFile(io.BytesIO(contenido)) as zf:
            xml_bytes = None
            for nombre_interno in zf.namelist():
                if 'META-INF' in nombre_interno:
                    continue
                if pathlib.Path(nombre_interno).suffix.lower() not in ('.musicxml', '.xml', '.mxl'):
                    continue
                xml_bytes = zf.read(nombre_interno)
                break
        if xml_bytes is None:
            raise ValueError('No se encontró el XML dentro del archivo .mxl.')
        return music21.converter.parseData(xml_bytes.decode('utf-8'))

    if extension in ('.mid', '.midi'):
        return music21.converter.parseData(contenido, format='midi')

    return music21.converter.parseData(contenido.decode('utf-8'))


def comparar_versiones(anterior, nueva_parts):
    """
    Compara (con music21, sin IA) las ediciones sugeridas mecánicamente ejecutables del
    análisis anterior contra el estado real de la nueva versión, para detectar si el
    problema señalado parece resuelto. Las sugerencias de texto libre (accion_tipo null)
    no se verifican automáticamente — quedan marcadas como 'sin_verificar'.
    """
    anterior_data = anterior.analysis_data or {}
    resultado = []

    try:
        score_anterior = _parsear_score_descifrado(anterior.score_file)
        parts_anterior = {p.partName: p for p in score_anterior.parts}
    except Exception:
        parts_anterior = {}

    parts_nueva_por_nombre = {p.partName: p for p in nueva_parts}

    for bloque in _bloques_validos(anterior_data.get('bloques'), 'comparar_versiones'):
        if not isinstance(bloque, dict):
            # Misma defensa que _auditar_citas_duplicaciones/_auditar_citas_ejecucion:
            # un bloque malformado en el análisis ANTERIOR (string suelto en vez de
            # objeto) no debe poder tumbar la comparación de versiones de la NUEVA.
            continue
        for edicion in bloque.get('ediciones_sugeridas', []):
            if not isinstance(edicion, dict):
                continue
            accion_tipo = edicion.get('accion_tipo')
            parte = edicion.get('parte')
            compas_desde = edicion.get('compas_desde')
            compas_hasta = edicion.get('compas_hasta')

            item = {
                'parte': parte,
                'compases': edicion.get('compases'),
                'accion': edicion.get('accion'),
                'detalle': edicion.get('detalle'),
            }

            if accion_tipo not in ('transponer_octava', 'silenciar') or compas_desde is None or compas_hasta is None:
                item['estado'] = 'sin_verificar'
                item['motivo'] = 'Sugerencia de texto libre — no se puede verificar automáticamente.'
                resultado.append(item)
                continue

            part_nueva = parts_nueva_por_nombre.get(parte)
            if part_nueva is None:
                item['estado'] = 'sin_verificar'
                item['motivo'] = f"La parte '{parte}' no se encontró en la nueva versión."
                resultado.append(item)
                continue

            try:
                fragmento_nuevo = part_nueva.measures(compas_desde, compas_hasta)
            except Exception:
                item['estado'] = 'sin_verificar'
                item['motivo'] = 'No se pudo extraer ese rango de compases en la nueva versión.'
                resultado.append(item)
                continue

            if accion_tipo == 'silenciar':
                sigue_sonando = len(fragmento_nuevo.recurse().notes) > 0
                item['estado'] = 'no_resuelto' if sigue_sonando else 'resuelto'
                item['motivo'] = (
                    'Esa parte sigue sonando en ese rango.' if sigue_sonando
                    else 'Esa parte ya no suena en ese rango — coincide con lo sugerido.'
                )
                resultado.append(item)
                continue

            # transponer_octava: comparamos el registro promedio de ese rango entre versiones
            direccion = edicion.get('direccion')
            pitches_nuevos = [
                p.ps for n in fragmento_nuevo.recurse().notes
                for p in (n.pitches if isinstance(n, music21.chord.Chord) else [n.pitch])
            ]

            part_anterior = parts_anterior.get(parte)
            pitches_anteriores = []
            if part_anterior is not None:
                try:
                    fragmento_anterior = part_anterior.measures(compas_desde, compas_hasta)
                    pitches_anteriores = [
                        p.ps for n in fragmento_anterior.recurse().notes
                        for p in (n.pitches if isinstance(n, music21.chord.Chord) else [n.pitch])
                    ]
                except Exception:
                    pitches_anteriores = []

            if not pitches_nuevos or not pitches_anteriores:
                item['estado'] = 'sin_verificar'
                item['motivo'] = 'No hay suficientes notas para comparar el registro en ese rango.'
                resultado.append(item)
                continue

            promedio_anterior = sum(pitches_anteriores) / len(pitches_anteriores)
            promedio_nuevo = sum(pitches_nuevos) / len(pitches_nuevos)
            diferencia = promedio_nuevo - promedio_anterior
            umbral = 6  # semitonos — evita falsos positivos por ajustes menores

            if direccion == 'arriba' and diferencia >= umbral:
                item['estado'] = 'resuelto'
                item['motivo'] = f"El registro subió ~{round(diferencia)} semitonos en ese rango."
            elif direccion == 'abajo' and diferencia <= -umbral:
                item['estado'] = 'resuelto'
                item['motivo'] = f"El registro bajó ~{round(abs(diferencia))} semitonos en ese rango."
            else:
                item['estado'] = 'no_resuelto'
                item['motivo'] = 'El registro en ese rango no parece haberse movido lo suficiente en la dirección sugerida.'
            resultado.append(item)

    return resultado


CLAVES_SCHEMA_FUGABLES = ('resumen_por_instrumento', 'bloques')


def _limpiar_fuga_json_en_resumen(resumen_general):
    """
    Defensa contra un comportamiento real del modelo confirmado en producción: en
    respuestas grandes, Claude a veces escribe (con comillas escapadas, JSON válido) una
    copia de otro campo del schema dentro del string de resumen_general. Si detectamos
    ese patrón — una subcadena que empieza con una clave conocida del schema y que,
    aislada, parsea como JSON válido con esa clave — cortamos el texto ahí, antes de la
    fuga, en vez de guardar el JSON crudo en el reporte final. En el peor caso el usuario
    ve un resumen un poco más corto de lo esperado; nunca ve datos sin procesar.
    """
    if not isinstance(resumen_general, str):
        return resumen_general

    decoder = json.JSONDecoder()
    mejor_corte = None
    for clave in CLAVES_SCHEMA_FUGABLES:
        patron = f'"{clave}"'
        idx = resumen_general.find(patron)
        while idx != -1:
            fragmento = resumen_general[idx:]
            try:
                # raw_decode (a diferencia de json.loads) parsea un único valor JSON
                # completo y tolera basura sobrante después. Le agregamos margen generoso
                # de llaves de cierre: si el fragmento ya trae su propio cierre (como la
                # fuga real observada en producción, que incluye una llave extra al
                # final) se detiene ahí solo y el resto queda como sobrante ignorado; si
                # no lo trae, usa una de las nuestras para cerrar correctamente.
                parseado, _ = decoder.raw_decode("{" + fragmento + "}}}")
                if isinstance(parseado, dict) and clave in parseado:
                    corte = idx
                    # La fuga suele venir precedida por la comilla/coma de cierre del
                    # string original — la recortamos también para que el texto quede limpio.
                    while corte > 0 and resumen_general[corte - 1] in '",':
                        corte -= 1
                    if mejor_corte is None or corte < mejor_corte:
                        mejor_corte = corte
                    break
            except (json.JSONDecodeError, ValueError):
                pass
            idx = resumen_general.find(patron, idx + 1)

    if mejor_corte is not None:
        return resumen_general[:mejor_corte].rstrip()
    return resumen_general


PATRON_VERIFICADO = re.compile(r'verificad[oa]s?|verified', re.IGNORECASE)
CAMPOS_PROSA_BLOQUE = ('analisis_cuerdas', 'analisis_maderas', 'analisis_metales_percusion', 'analisis_balance_y_fango', 'solucion_prosa')
LIMITES_CLAUSULA = re.compile(r'[.,;]')
# FASE 2B: el informe puede salir en español o en inglés (ver idioma del
# usuario, get_language()) -- ambas auditorías (esta y _auditar_citas_ejecucion
# más abajo) tienen que reconocer el vocabulario en los dos idiomas, nunca
# solo el que se usó para escribir esta constante originalmente.
NEGACIONES_VERIFICADO = ('sin', 'no', 'not', 'without')


def _hay_negacion_cercana(texto, inicio_match):
    """
    Busca una negación ('sin'/'no'/'not'/'without' — cubre también 'sin que', 'no hay',
    'no está', 'not confirmed') en toda la cláusula que contiene esta aparición de
    'verificado'/'verificada'/'verified', delimitada hacia atrás por el punto, coma o
    punto y coma más cercano (o el inicio del texto si no hay ninguno) — no una
    cantidad fija de palabras. La negación rige sobre la cláusula, no sobre N palabras,
    así que esto se ajusta mejor que una ventana arbitraria. Heurística, no un parser
    real: no captura negación al 100%, solo reduce falsos positivos obvios (ej. "sin
    ser doblaje verificado").
    """
    antes = texto[:inicio_match]
    limites = [m.end() for m in LIMITES_CLAUSULA.finditer(antes)]
    clausula = antes[limites[-1]:] if limites else antes
    palabras = re.findall(r"\w+", clausula, re.UNICODE)
    return any(p.lower() in NEGACIONES_VERIFICADO for p in palabras)


def _bloques_validos(valor, contexto, nombre_campo='bloques'):
    """
    Normaliza `valor` (típicamente final_data['bloques'], pero también
    reutilizado para resumen_por_instrumento -- ver nombre_campo) a una
    lista real antes de que algo lo itere -- bug real de producción
    (incidente confirmado, no hipotético): `valor or []` deja pasar
    cualquier valor truthy tal cual, y si ese campo terminó siendo un
    STRING (una respuesta truncada puede dejar un campo a medio parsear
    como texto en vez de lista, ver el comentario grande en
    comparar_versiones/_auditar_citas_ejecucion sobre JSON truncado),
    `for elemento in valor:` lo recorre CARÁCTER POR CARÁCTER. Dos
    variantes del mismo incidente, ambas confirmadas en producción:
      - Para las auditorías (que loggean un warning por elemento no-dict):
        decenas de miles de líneas de log por segundo, colgó el proceso.
      - Para orquestador_pdf.html ({% for bloque in data.bloques %}, sin
        ningún chequeo de tipo): un <div> casi vacío por cada carácter,
        xhtml2pdf nunca terminaba de maquetar el PDF -- "se queda dando
        vueltas eternamente", nunca una excepción.

    Devuelve `valor` tal cual si ya es una lista real; si no, loggea UNA
    sola advertencia (nunca una por elemento/carácter) y devuelve una lista
    vacía, para que el resto del código siga su camino normal ("no hay
    ningún bloque/entrada") en vez de romper o colgarse.
    """
    if isinstance(valor, list):
        return valor
    if valor:
        logger.warning(
            "%s: '%s' no es una lista (tipo %s), se trata como vacía -- "
            "evita iterar carácter por carácter si es un string.",
            contexto, nombre_campo, type(valor).__name__,
        )
    return []


def _validar_forma_final_data(final_data, contexto):
    """
    Valida que la respuesta de Claude tenga la forma mínima utilizable antes de
    someterla a cualquier otro paso (auditorías, cobro de crédito, guardado como
    éxito) -- incidente real: ScoreAnalysis id=27, 'bloques' llegó como un string
    con un ':' faltante en medio de contenido por lo demás bien formado (ni
    truncamiento por max_tokens ni doble serialización, confirmado con
    scripts/diagnosticar_corrupcion.py), y tanto el parseo estricto propio
    (json.loads sobre json_bruto_tool_use) como el fallback tool_use_block.input
    del SDK lo dejaron pasar sin que nada lo marcara como inválido.

    Las claves requeridas por bloque/por entrada de resumen_por_instrumento se
    leen directamente de ORQUESTACION_TOOL (una sola fuente de verdad) en vez de
    duplicarlas acá a mano.

    Solo logea y devuelve bool -- qué hacer con el resultado (reintentar,
    guardar estado de error, cobrar) queda en el llamador.
    """
    if not isinstance(final_data, dict):
        logger.warning("%s: final_data no es un dict (tipo %s).", contexto, type(final_data).__name__)
        return False

    for clave in ('resumen_general', 'bloques', 'resumen_por_instrumento'):
        if clave not in final_data:
            logger.warning("%s: falta la clave de nivel superior '%s'.", contexto, clave)
            return False

    if not isinstance(final_data['resumen_general'], str) or not final_data['resumen_general'].strip():
        logger.warning("%s: 'resumen_general' no es un string no vacío.", contexto)
        return False

    bloques = final_data['bloques']
    if not isinstance(bloques, list) or not bloques:
        logger.warning(
            "%s: 'bloques' no es una lista no vacía (tipo %s).", contexto, type(bloques).__name__,
        )
        return False

    claves_bloque = ORQUESTACION_TOOL['input_schema']['properties']['bloques']['items']['required']
    for i, bloque in enumerate(bloques):
        if not isinstance(bloque, dict) or not all(c in bloque for c in claves_bloque):
            logger.warning("%s: bloques[%d] no es un dict con todas las claves requeridas.", contexto, i)
            return False

    resumen = final_data['resumen_por_instrumento']
    if not isinstance(resumen, list) or not resumen:
        logger.warning(
            "%s: 'resumen_por_instrumento' no es una lista no vacía (tipo %s).",
            contexto, type(resumen).__name__,
        )
        return False

    claves_resumen = ORQUESTACION_TOOL['input_schema']['properties']['resumen_por_instrumento']['items']['required']
    for i, item in enumerate(resumen):
        if not isinstance(item, dict) or not all(c in item for c in claves_resumen):
            logger.warning("%s: resumen_por_instrumento[%d] no es un dict con todas las claves requeridas.", contexto, i)
            return False

    return True


def _auditar_citas_duplicaciones(bloques, duplicaciones_verificadas):
    """
    Auditoría determinística (sin IA, solo logging) de que cada uso de la palabra
    "verificado"/"verificada" en el texto de un bloque esté respaldado por una entrada
    real en duplicaciones_verificadas, citada en duplicaciones_citadas de ese mismo
    bloque. No modifica final_data ni bloquea nada — solo deja registro para juntar
    casos reales antes de decidir si hace falta rechazar/reintentar la respuesta.
    """
    for bloque in _bloques_validos(bloques, 'auditoria_duplicaciones'):
        if not isinstance(bloque, dict):
            # Defensa real: en respuestas grandes (max_tokens=120000) Claude a
            # veces no respeta estrictamente el schema del tool_use y un
            # elemento de `bloques` sale como string suelto en vez de objeto
            # (confirmado en producción: 'str' object has no attribute 'get'
            # tumbaba TODO el análisis, perdiendo el crédito ya cobrado, por
            # un solo bloque malformado). Se saltea solo ese bloque -- esto es
            # auditoría de logging, nunca debe poder romper el análisis real.
            logger.warning("auditoria_duplicaciones: bloque no es un dict, se omite: %r", bloque)
            continue
        citas = [c for c in (bloque.get('duplicaciones_citadas') or []) if isinstance(c, dict)]
        texto = ' '.join(bloque.get(c, '') or '' for c in CAMPOS_PROSA_BLOQUE)
        texto += ' ' + ' '.join(
            e.get('detalle', '') or '' for e in bloque.get('ediciones_sugeridas', []) if isinstance(e, dict)
        )
        usa_verificado = any(
            not _hay_negacion_cercana(texto, m.start())
            for m in PATRON_VERIFICADO.finditer(texto)
        )

        if usa_verificado and not citas:
            logger.warning(
                "auditoria_duplicaciones: bloque %r usa 'verificado'/'verificada' en el "
                "texto pero duplicaciones_citadas está vacío. Texto: %.300s",
                bloque.get('rango_compases'), texto,
            )
            continue

        for cita in citas:
            existe = any(
                {cita.get('parte_a'), cita.get('parte_b')} == {v['parte_a'], v['parte_b']}
                and cita.get('tipo') == v['tipo']
                and cita.get('compas_desde') is not None and cita.get('compas_hasta') is not None
                and cita['compas_desde'] <= v['compas_hasta']
                and cita['compas_hasta'] >= v['compas_desde']
                for v in duplicaciones_verificadas
            )
            if not existe:
                logger.warning(
                    "auditoria_duplicaciones: bloque %r citó una duplicación inventada: %r "
                    "— no coincide con ninguna entrada real de duplicaciones_verificadas.",
                    bloque.get('rango_compases'), cita,
                )


# FASE 2B: vocabulario bilingüe (ES/EN) para los 4 tópicos de
# alertas_ejecucion_verificadas -- el informe puede salir en cualquiera de los
# dos idiomas (ver get_language() en _generar_analisis_orquestacion).
# A diferencia de "verificado" (una sola palabra inequívoca), acá no hay un
# marcador léxico único por tópico -- esto es necesariamente más ambiguo y
# heurístico que _auditar_citas_duplicaciones, con falsos positivos/negativos
# reales esperables (mismo espíritu que ya admite _hay_negacion_cercana).
PATRON_TEMA_AIRE = re.compile(
    r'aire|resisten\w*|respir\w*|fatiga|sin pausa|continu\w*|breath\w*|stamina|endurance|without (a )?break',
    re.IGNORECASE,
)
PATRON_TEMA_SALTO = re.compile(r'\bsaltos?\b|\bleaps?\b', re.IGNORECASE)
PATRON_TEMA_DENSIDAD = re.compile(r'densidad r[ií]tmica|rhythmic density', re.IGNORECASE)
# "registro agudo/grave" solo mencionado (sin dinámica extrema en la misma
# cláusula) es comentario orquestal normal, no una afirmación de
# cruce_dinamica_registro -- por eso ese tópico exige las DOS señales juntas
# (ver _menciona_cruce_dinamica_registro), nunca una sola palabra suelta.
PATRON_REGISTRO_EXTREMO = re.compile(r'registro (agudo|grave|extremo)|extreme register|(high|low) register', re.IGNORECASE)
PATRON_DINAMICA_EXTREMA_TEXTO = re.compile(r'\bf{2,3}\b|\bp{2,3}\b|fortissimo|pianissimo', re.IGNORECASE)


def _menciona_cruce_dinamica_registro(clausula):
    return bool(PATRON_REGISTRO_EXTREMO.search(clausula)) and bool(PATRON_DINAMICA_EXTREMA_TEXTO.search(clausula))


def _clausulas(texto):
    """Parte texto en cláusulas delimitadas por . , ; -- mismo criterio que
    _hay_negacion_cercana, reutilizado acá para los tópicos de ejecución."""
    limites = [0] + [m.end() for m in LIMITES_CLAUSULA.finditer(texto)] + [len(texto)]
    return [texto[limites[i]:limites[i + 1]] for i in range(len(limites) - 1)]


TIPOS_EJECUCION_CITABLES = ('tiempo_aire', 'salto_melodico', 'cruce_dinamica_registro', 'densidad_ritmica')

# PUNTO J del reporte de bugs: mapeo tópico->detector, usado para un chequeo
# de cobertura POR TÓPICO (no "¿citó algo?" en general) -- confirmado en un
# informe real (bloque 16-17 de "Flauta exagerada"): el texto afirmaba
# "densidad rítmica elevada... según lo medido" para Piccolo/Flauta/Oboe,
# pero alertas_ejecucion_citadas solo traía una cita de tiempo_aire (de
# Piccolo, para un rango de compases distinto) -- el chequeo viejo
# ("¿citas no está vacío?") daba por bueno cualquier cita, sin importar que
# ninguna fuera realmente de tipo densidad_ritmica.
TEMA_A_TIPO_DETECTOR = {
    'tiempo_aire': lambda clausula: bool(PATRON_TEMA_AIRE.search(clausula)),
    'salto_melodico': lambda clausula: bool(PATRON_TEMA_SALTO.search(clausula)),
    'densidad_ritmica': lambda clausula: bool(PATRON_TEMA_DENSIDAD.search(clausula)),
    'cruce_dinamica_registro': _menciona_cruce_dinamica_registro,
}


def _auditar_citas_ejecucion(bloques, alertas_compactas):
    """
    Auditoría determinística (sin IA, solo logging) análoga a
    _auditar_citas_duplicaciones, para los 4 tópicos de
    alertas_ejecucion_verificadas (FASE 2B). No modifica final_data ni
    bloquea nada -- mismo criterio que la auditoría de duplicaciones.
    """
    alertas_por_tipo_instrumento = {}
    for a in alertas_compactas:
        if a.get('tipo') in TIPOS_EJECUCION_CITABLES:
            alertas_por_tipo_instrumento.setdefault((a['tipo'], a.get('instrumento')), []).append(a)

    # Normalizado UNA sola vez acá -- se reusa tal cual más abajo al llamar a
    # detectar_alertas_criticas_no_comentadas, para no loggear la misma
    # advertencia de "'bloques' no es una lista" dos veces por la misma causa.
    bloques = _bloques_validos(bloques, 'auditoria_ejecucion')

    for bloque in bloques:
        if not isinstance(bloque, dict):
            # Misma defensa que _auditar_citas_duplicaciones (ver ahí el
            # comentario completo): un bloque malformado (string suelto en vez
            # de objeto) no debe poder tumbar el análisis entero.
            logger.warning("auditoria_ejecucion: bloque no es un dict, se omite: %r", bloque)
            continue
        citas = [c for c in (bloque.get('alertas_ejecucion_citadas') or []) if isinstance(c, dict)]
        texto = ' '.join(bloque.get(c, '') or '' for c in CAMPOS_PROSA_BLOQUE)
        texto += ' ' + ' '.join(
            e.get('detalle', '') or '' for e in bloque.get('ediciones_sugeridas', []) if isinstance(e, dict)
        )

        # PUNTO J: chequeo POR TÓPICO -- un bloque puede citar un tipo
        # (ej. tiempo_aire) y a la vez mencionar en prosa otro tipo sin
        # ninguna cita que lo respalde (ej. densidad_ritmica); el chequeo
        # viejo ("¿hay ALGUNA cita?") no distinguía esto.
        clausulas = _clausulas(texto)
        tipos_citados = {c.get('tipo') for c in citas}
        for tipo, detector in TEMA_A_TIPO_DETECTOR.items():
            if tipo not in tipos_citados and any(detector(clausula) for clausula in clausulas):
                logger.warning(
                    "auditoria_ejecucion: bloque %r menciona %s pero no tiene ninguna entrada de ese "
                    "tipo en alertas_ejecucion_citadas. Texto: %.300s",
                    bloque.get('rango_compases'), tipo, texto,
                )

        for cita in citas:
            candidatas = alertas_por_tipo_instrumento.get((cita.get('tipo'), cita.get('instrumento')), [])
            coincidentes = [
                a for a in candidatas
                if cita.get('compas_desde') is not None and cita.get('compas_hasta') is not None
                and cita['compas_desde'] <= a.get('compas_hasta', a.get('compas', -1))
                and cita['compas_hasta'] >= a.get('compas_desde', a.get('compas', 10**9))
            ]
            if not coincidentes:
                logger.warning(
                    "auditoria_ejecucion: bloque %r citó una alerta de ejecución inventada: %r "
                    "— no coincide con ninguna entrada real de alertas_ejecucion_verificadas.",
                    bloque.get('rango_compases'), cita,
                )
                continue

            # PUNTO B del reporte de bugs: el nivel que la cita declara tiene
            # que coincidir con el nivel real de la(s) entrada(s) que
            # coinciden -- un desvío significa que el informe usó un nivel
            # distinto al medido (ej. citó "aviso" para algo que en realidad
            # es "critico").
            nivel_citado = cita.get('nivel')
            if nivel_citado is not None:
                niveles_reales = {a.get('nivel') for a in coincidentes if a.get('nivel') is not None}
                if niveles_reales and nivel_citado not in niveles_reales:
                    logger.warning(
                        "auditoria_ejecucion: bloque %r citó nivel %r para %r, pero el nivel real "
                        "de la entrada correspondiente es %r.",
                        bloque.get('rango_compases'), nivel_citado, cita, niveles_reales,
                    )

    # PUNTO A del reporte de bugs: a diferencia de los dos chequeos de arriba
    # (mención sin cita / cita inventada, ambos por bloque), esto es una
    # pasada de COBERTURA sobre el informe completo -- una alerta crítica que
    # ningún bloque citó en absoluto, el caso más grave (el modelo la omitió
    # por completo, no solo sin citarla formalmente).
    for alerta in detectar_alertas_criticas_no_comentadas(bloques, alertas_compactas):
        logger.warning(
            "auditoria_ejecucion: alerta crítica sin ninguna cita en todo el informe: %r", alerta,
        )


def detectar_alertas_criticas_no_comentadas(bloques, alertas_compactas):
    """
    PUNTO A del reporte de bugs sobre "Flauta exagerada": respaldo
    determinístico (sin IA) de las alertas de nivel 'critico' en
    alertas_ejecucion_verificadas que ningún bloque citó en
    alertas_ejecucion_citadas, en TODO el informe -- confirmado con el
    análisis real id=26: la alerta crítica de Flute (compases 5-23, 30s
    reales) no aparecía citada en ningún bloque, y el resumen por
    instrumento apenas decía "frases largas que exigen fraseo cuidado", sin
    reflejar que era una medición crítica real.

    Se usa en dos lugares: acá mismo (_auditar_citas_ejecucion, para
    loggear) y en _generar_analisis_orquestacion (para mostrarse tal cual al
    usuario, en final_data['alertas_criticas_no_comentadas'], cuando no está
    vacía -- un respaldo visible de lo que el modelo omitió, no solo un
    registro interno).
    """
    citadas = []
    for bloque in _bloques_validos(bloques, 'auditoria_ejecucion'):
        if not isinstance(bloque, dict):
            continue
        citadas.extend(c for c in (bloque.get('alertas_ejecucion_citadas') or []) if isinstance(c, dict))

    no_comentadas = []
    for alerta in alertas_compactas:
        if alerta.get('nivel') != 'critico' or alerta.get('tipo') not in TIPOS_EJECUCION_CITABLES:
            continue
        fue_citada = any(
            cita.get('tipo') == alerta.get('tipo') and cita.get('instrumento') == alerta.get('instrumento')
            and cita.get('compas_desde') is not None and cita.get('compas_hasta') is not None
            and cita['compas_desde'] <= alerta.get('compas_hasta', alerta.get('compas', -1))
            and cita['compas_hasta'] >= alerta.get('compas_desde', alerta.get('compas', 10**9))
            for cita in citadas
        )
        if not fue_citada:
            no_comentadas.append(alerta)
    return no_comentadas


# PUNTO I del reporte de bugs: identificadores internos de los datos (ej.
# "intervalo_fijo", "tiempo_aire") filtrándose tal cual al texto en prosa en
# vez de traducirse a lenguaje musical natural. A diferencia de los otros
# tópicos auditados (ambiguos, requieren heurística de vocabulario), esto no
# es ambiguo: prosa real en cualquier idioma nunca usa snake_case, así que
# un simple patrón de "palabra_con_guion_bajo" alcanza, sin falsos positivos
# esperables.
PATRON_IDENTIFICADOR_CON_GUION_BAJO = re.compile(r'\b[a-zA-ZáéíóúñÁÉÍÓÚÑ]+_[a-zA-ZáéíóúñÁÉÍÓÚÑ_]+\b')


def _auditar_identificadores_con_guion_bajo(final_data):
    """
    Auditoría determinística (sin IA, solo logging) -- confirmado en un
    informe real ("intervalo_fijo" citado tal cual en prosa en vez de "a un
    intervalo fijo"): busca cualquier identificador con guion bajo filtrado
    en resumen_general, en los campos de prosa de cada bloque (incluyendo el
    detalle de sus ediciones_sugeridas), y en la descripción de cada entrada
    de resumen_por_instrumento. No modifica nada, mismo criterio que el
    resto de las auditorías de esta fase.
    """
    if not isinstance(final_data, dict):
        return

    resumen_general = final_data.get('resumen_general')
    if isinstance(resumen_general, str):
        encontrados = PATRON_IDENTIFICADOR_CON_GUION_BAJO.findall(resumen_general)
        if encontrados:
            logger.warning(
                "auditoria_higiene_texto: resumen_general contiene identificador(es) con guion bajo "
                "sin traducir: %r", encontrados,
            )

    for bloque in _bloques_validos(final_data.get('bloques'), 'auditoria_higiene_texto'):
        if not isinstance(bloque, dict):
            continue
        texto = ' '.join(bloque.get(c, '') or '' for c in CAMPOS_PROSA_BLOQUE)
        texto += ' ' + ' '.join(
            e.get('detalle', '') or '' for e in (bloque.get('ediciones_sugeridas') or []) if isinstance(e, dict)
        )
        encontrados = PATRON_IDENTIFICADOR_CON_GUION_BAJO.findall(texto)
        if encontrados:
            logger.warning(
                "auditoria_higiene_texto: bloque %r contiene identificador(es) con guion bajo "
                "sin traducir: %r", bloque.get('rango_compases'), encontrados,
            )

    for r in final_data.get('resumen_por_instrumento') or []:
        if not isinstance(r, dict):
            continue
        descripcion = r.get('descripcion')
        if isinstance(descripcion, str):
            encontrados = PATRON_IDENTIFICADOR_CON_GUION_BAJO.findall(descripcion)
            if encontrados:
                logger.warning(
                    "auditoria_higiene_texto: resumen_por_instrumento de %r contiene identificador(es) "
                    "con guion bajo sin traducir: %r", r.get('instrumento'), encontrados,
                )


UMBRAL_PUNTAJE_CONFIRMACION = 800  # ver justificación en CLAUDE.md / historial de diseño — punto de partida, no calibrado

# FASE 2B (commit 3): créditos a cobrar cuando, pese a max_tokens=120000 (ver
# la llamada a la API más abajo), el informe IGUAL se corta por longitud
# (stop_reason == 'max_tokens', ver `truncado` en _generar_analisis_orquestacion
# -- debería ser un caso rarísimo ahora). La llamada a la API ya se pagó igual
# (no hay forma de evitar ese costo real), pero el usuario no recibió un
# informe completo, así que no se le cobra nada -- confirmado con el usuario.
CREDITOS_SI_TRUNCADO = 0

# Punto 2 del plan post-incidente id=27: si el intento 1 da una respuesta con
# forma inválida (_validar_forma_final_data), se reintenta UNA vez -- pero
# nunca a ciegas. PythonAnywhere mata el proceso completo a los 300s
# (LIMITE_PROCESO_PYTHONANYWHERE_SEGUNDOS); con los tiempos reales medidos
# para una obra de tamaño medio (106-145s por intento, ver
# scripts/diagnosticar_corrupcion.py), un segundo intento completo puede
# acercarse demasiado a ese límite -- y a diferencia de un timeout HTTP
# común, el kill de proceso no deja ni guardar el estado de error. Antes de
# lanzar el intento 2 se exige que (tiempo ya transcurrido + duración del
# intento anterior) quede por debajo de LIMITE_PROCESO_PYTHONANYWHERE_SEGUNDOS
# menos este margen; si no entra, se salta el reintento y se guarda
# directamente el estado de error (ver _generar_analisis_orquestacion).
# Con los tiempos reales de las 4 corridas de "Flauta exagerada" (106.7/132.4/
# 145.0/128.6s), el reintento entraría en 1 de esas 4 combinaciones -- valor
# de partida, no calibrado, por eso es una constante con nombre y no un
# número suelto en el medio del código.
MARGEN_SEGURIDAD_REINTENTO_SEGUNDOS = 60
LIMITE_PROCESO_PYTHONANYWHERE_SEGUNDOS = 300
MOTIVO_CONFIRMACION_OBRA_GRANDE = (
    "Esta obra tiene una escala considerable — un análisis con este nivel de detalle "
    "va a consumir 2 créditos en lugar de 1. ¿Querés continuar?"
)
MOTIVO_CREDITOS_INSUFICIENTES_OBRA_GRANDE = (
    "Esta obra tiene una escala considerable — un análisis con este nivel de detalle "
    "necesita 2 créditos, y tu saldo actual no alcanza."
)


def _calcular_puntaje_obra(total_instrumentos, measures_data):
    """
    Puntaje determinístico usado para decidir si una obra es lo bastante grande
    como para pedir confirmación antes de gastar créditos: instrumentos × compases.
    Reutiliza measures_data ya calculado en el pipeline (no vuelve a recorrer music21)
    — total_compases es el máximo entre partes, no la suma, porque compases es una
    propiedad de la obra, no de cada instrumento por separado.
    """
    total_compases = max((len(v) for v in measures_data.values()), default=0)
    return total_instrumentos * total_compases


def _desambiguar_nombres_partes(parts):
    """
    Partes con el mismo nombre (ej. "Trumpet 1"/"Trumpet 2" ambas exportadas con
    partName="Trumpet") se desambiguan ANTES de usar el nombre como clave de
    cualquier dict (measures_data, estadisticas_por_instrumento) -- sin esto, la
    segunda parte pisaba silenciosamente los datos de la primera en todas las
    salidas. Se agrega un sufijo numérico solo a los nombres que realmente se
    repiten; un nombre único no se toca. Devuelve una lista alineada 1 a 1 con
    `parts`.
    """
    nombres_crudos = [p.partName or "Instrumento Desconocido" for p in parts]
    conteo_nombres = Counter(nombres_crudos)
    contador_repetidos = Counter()
    nombres_unicos = []
    for nombre in nombres_crudos:
        if conteo_nombres[nombre] > 1:
            contador_repetidos[nombre] += 1
            nombres_unicos.append(f"{nombre} {contador_repetidos[nombre]}")
        else:
            nombres_unicos.append(nombre)
    return nombres_unicos


def _generar_analisis_orquestacion(analysis, version_de, creditos_a_cobrar, omitir_chequeo_tamano=False):
    """
    Generador NDJSON compartido por orquestador_analizar (primer intento, 1 crédito,
    puede terminar pidiendo confirmación si la obra es grande) y
    orquestador_analizar_confirmado (segundo paso ya confirmado por el usuario, 2
    créditos, omitir_chequeo_tamano=True salta directo a analizar). Factorizado a
    función de módulo (en vez de closure) porque ahora tiene dos puntos de entrada.
    """
    from .services import consumir_credito_analisis, consumir_creditos_analisis_multiple, CreditosInsuficientesError
    profile, _ = UserProfile.objects.get_or_create(user=analysis.user)

    # Heartbeat inicial: que la conexión tenga tráfico desde el primer instante,
    # antes incluso de arrancar el parseo con music21.
    yield json.dumps({"heartbeat": True}) + "\n"

    try:
        score = _parsear_score_descifrado(analysis.score_file)
        parts = score.parts
        nombres_unicos = _desambiguar_nombres_partes(parts)
        instrument_names = [n for p, n in zip(parts, nombres_unicos) if p.partName]

        try:
            key_sig = score.analyze('key')
            key_str = str(key_sig)
        except:
            key_str = "Unknown"

        time_sig = score.recurse().getElementsByClass(music21.meter.TimeSignature)
        ts = time_sig[0].ratioString if time_sig else "Unknown"

        tempos = score.recurse().getElementsByClass(music21.tempo.MetronomeMark)
        tempo = tempos[0].number if tempos else "Unknown"

        measures_data = {}
        estadisticas_por_instrumento = {}
        alertas_viabilidad = []
        # alertas_ejecucion: capa de métricas determinísticas de ejecución
        # (tiempo de aire, densidad rítmica, saltos melódicos, cruce
        # dinámica×registro -- trainer/metricas_ejecucion.py). Se calcula acá
        # adentro, instrumento por instrumento, junto con alertas_viabilidad --
        # NO es una segunda pasada sobre `parts`, reusa el heartbeat que ya se
        # emite una vez por instrumento más abajo. Igual que alertas_viabilidad,
        # se mezcla a final_data recién DESPUÉS de la respuesta de Claude (ver
        # más abajo) -- nunca entra en analysis_data/el prompt, cero tokens de
        # impacto.
        from .metricas_ejecucion import calcular_metricas_de_parte, construir_mapa_tiempos
        alertas_ejecucion = {'tramos_aire': [], 'densidad_ritmica': [], 'saltos_melodicos': [], 'cruce_dinamica_registro': []}
        avisos_ejecucion_acumulados = {}
        hubo_dynamic_en_la_obra = False
        # Mapa de tiempo UNA sola vez para TODA la obra, nunca por parte -- una
        # parte sin su propia marca de tempo no ve la de otra parte del mismo
        # Score si se calcula por separado (confirmado con un caso de prueba
        # real), y en una partitura real el tempo casi siempre se escribe una
        # sola vez, no replicado en cada pentagrama.
        tiempos_por_id_ejecucion, tempo_asumido = construir_mapa_tiempos(score)
        for part, part_name in zip(parts, nombres_unicos):
            # nombres_hermanos: nombres YA desambiguados del resto de las partes de
            # esta misma obra, para que resolver_instrumento pueda usar contexto
            # cruzado (ej. distinguir una voz "Alto" ambigua según si hay otras
            # voces de coro entre las hermanas) sin confundirse por el sufijo propio.
            nombres_hermanos = [n for n in nombres_unicos if n != part_name]
            measures = part.getElementsByClass(music21.stream.Measure)

            # PUNTO 2/G: canonico e intervalo_real resueltos ACÁ, antes de
            # construir measures_data, para que las alturas que se le mandan
            # al modelo (PUNTO H del reporte de bugs) también estén en
            # SONIDO REAL -- antes se mandaban escritas (element.nameWithOctave
            # crudo), por eso el informe citaba "Sol5, Fa#5" de una Trompa que
            # en realidad suenan Do5/Si4 (transpone -7). Mismo resolver que
            # usa calcular_metricas_de_parte internamente; intervalo_real_parte
            # (PUNTO G) es la transposición real del archivo si la trae (ej.
            # <transpose> de MusicXML para Glockenspiel/Xilófono/Celesta),
            # con prioridad sobre TRANSPOSICION_ESCRITO_A_SONANDO.
            canonico_parte, _nivel_resolucion_parte, intervalo_real_parte = resolver_instrumento(part, part_name, nombres_hermanos)

            part_data = []
            for m in list(measures):
                m_dict = {'number': m.number, 'notes': []}
                for element in m.recurse().notes:
                    if isinstance(element, music21.note.Note):
                        p_sonando = pitch_a_sonando(element.pitch, canonico_parte, intervalo_real_parte)
                        m_dict['notes'].append(f"{p_sonando.nameWithOctave} ({element.duration.type})")
                    elif isinstance(element, music21.chord.Chord):
                        chord_notes = "-".join([
                            pitch_a_sonando(n.pitch, canonico_parte, intervalo_real_parte).nameWithOctave
                            for n in element.notes
                        ])
                        m_dict['notes'].append(f"[{chord_notes}] ({element.duration.type})")

                dynamics = m.recurse().getElementsByClass(music21.dynamics.Dynamic)
                for d in dynamics:
                    m_dict['notes'].append(f"Dinámica: {d.value}")

                part_data.append(m_dict)
            measures_data[part_name] = part_data
            estadisticas_por_instrumento[part_name] = calcular_estadisticas_parte(part, canonico_parte, intervalo_real_parte)
            alertas_viabilidad.extend(evaluar_viabilidad_instrumental(part_name, part))

            resultado_ejecucion, hubo_dynamic_parte = calcular_metricas_de_parte(part, part_name, avisos_ejecucion_acumulados, tiempos_por_id_ejecucion, nombres_hermanos=nombres_hermanos)
            hubo_dynamic_en_la_obra = hubo_dynamic_en_la_obra or hubo_dynamic_parte
            for tramo in resultado_ejecucion['tramos_aire']:
                alertas_ejecucion['tramos_aire'].append({**tramo, 'instrumento': part_name})
            if resultado_ejecucion['densidad_ritmica']:
                alertas_ejecucion['densidad_ritmica'].append({'instrumento': part_name, 'picos': resultado_ejecucion['densidad_ritmica']})
            if resultado_ejecucion['saltos_melodicos']['mas_grandes']:
                alertas_ejecucion['saltos_melodicos'].append({'instrumento': part_name, **resultado_ejecucion['saltos_melodicos']})
            for cruce in resultado_ejecucion['cruce_dinamica_registro']:
                alertas_ejecucion['cruce_dinamica_registro'].append({**cruce, 'instrumento': part_name})

            # Heartbeat por instrumento: en una obra con muchas partes, el parseo en
            # sí puede tardar — esto evita huecos largos de silencio antes de llegar
            # siquiera a llamar a Claude.
            yield json.dumps({"heartbeat": True}) + "\n"

        alertas_ejecucion['avisos'] = list(avisos_ejecucion_acumulados.values())
        if not hubo_dynamic_en_la_obra:
            alertas_ejecucion['avisos'].append({
                'tipo': 'obra_sin_dinamica', 'instrumento': None, 'valor': None, 'ocurrencias': 1,
            })
        if tempo_asumido:
            alertas_ejecucion['avisos'].append({
                'tipo': 'tempo_asumido', 'instrumento': None, 'valor': 120, 'ocurrencias': 1,
            })

        # Puntaje de tamaño y chequeo de créditos, antes de gastar nada en la API.
        # Se calcula siempre (incluso en el camino ya confirmado) porque es gratis y
        # queda guardado para calibrar el umbral más adelante con datos reales.
        puntaje_obra = _calcular_puntaje_obra(len(parts), measures_data)
        analysis.puntaje_obra = puntaje_obra
        disponibles = profile.creditos_analisis + profile.creditos_bonus

        pide_confirmacion = (not omitir_chequeo_tamano) and (puntaje_obra > UMBRAL_PUNTAJE_CONFIRMACION)
        if pide_confirmacion:
            analysis.save(update_fields=['puntaje_obra'])
            if disponibles < 2:
                yield json.dumps({
                    'status': 'creditos_insuficientes',
                    'analysis_id': analysis.id,
                    'creditos_estimados': 2,
                    'creditos_disponibles': disponibles,
                    'motivo': MOTIVO_CREDITOS_INSUFICIENTES_OBRA_GRANDE,
                }) + "\n"
            else:
                yield json.dumps({
                    'status': 'confirmar',
                    'analysis_id': analysis.id,
                    'creditos_estimados': 2,
                    'motivo': MOTIVO_CONFIRMACION_OBRA_GRANDE,
                }) + "\n"
            return

        if disponibles < creditos_a_cobrar:
            analysis.save(update_fields=['puntaje_obra'])
            yield json.dumps({'status': 'creditos_insuficientes', 'analysis_id': analysis.id,
                               'creditos_estimados': creditos_a_cobrar, 'creditos_disponibles': disponibles,
                               'motivo': 'No había créditos suficientes para completar este análisis.'}) + "\n"
            return

        densidad_por_compas = calcular_densidad_por_compas(parts)
        duplicaciones_verificadas = detectar_duplicaciones_verificadas(parts, nombres_unicos)
        # Versión compacta y acotada de alertas_ejecucion para que Claude la
        # pueda citar (alertas_ejecucion_citadas, ver ORQUESTACION_TOOL) --
        # FASE 2B. Distinta de `alertas_ejecucion` (la variable de arriba, sin
        # topes, pensada para el panel UI): ver el costo en tokens medido en
        # el plan de FASE 2B antes de tocar esto.
        from .metricas_ejecucion import compactar_alertas_para_prompt
        alertas_ejecucion_verificadas = compactar_alertas_para_prompt(alertas_ejecucion)

        analysis_data = {
            'instruments': instrument_names,
            'key_signature': key_str,
            'time_signature': ts,
            'tempo': tempo,
            'measures_data': measures_data,
            'estadisticas_por_instrumento': estadisticas_por_instrumento,
            'duplicaciones_verificadas': duplicaciones_verificadas,
            'alertas_ejecucion_verificadas': alertas_ejecucion_verificadas,
        }

        api_key = os.environ.get("ANT_TEST_API_KEY_2")
        if api_key:
            client = anthropic.Anthropic(api_key=api_key)

            prompt = f"Analizá la siguiente estructura de datos musicales extraída de la partitura:\n{json.dumps(analysis_data, ensure_ascii=False)}"
            # Idioma del informe: mismo mecanismo que el resto del sitio
            # (get_language(), ya usado por _a_solfeo/evaluar_viabilidad_instrumental)
            # en vez de un parámetro nuevo. Se agrega acá, al turno de usuario
            # (que YA varía en cada request y nunca lleva cache_control), nunca
            # al bloque de system cacheado (GUIA_ESTILO_ORQUESTAL) -- así el
            # cache del system prompt no se invalida según el idioma elegido.
            from django.utils.translation import get_language
            if get_language() == 'en':
                prompt += "\n\nEscribí todo el texto de salida (resumen_general, los campos de prosa de cada bloque, y resumen_por_instrumento) en inglés."

            total_compases = max((len(v) for v in measures_data.values()), default=0)

            def _un_intento_claude(numero_intento):
                """
                Un llamado completo a Claude (stream + parseo estricto/fallback). No
                decide qué hacer con un resultado inválido -- esa decisión (aceptar,
                reintentar, o darse por vencido) es del llamador, ver el loop de
                reintento más abajo. `return (final_data, message, tiempo_intento,
                tiene_tool_use_block, json_bruto_tool_use)` -- se consume con
                `yield from` para que los heartbeats sigan llegando al frontend
                durante la llamada.
                `final_data` es None cuando `tiene_tool_use_block` es False (Claude no
                llamó a la tool -- nunca se reintentó esto históricamente, se mantiene
                así) o cuando sí hubo tool_use_block pero su forma no validó
                (_validar_forma_final_data) -- el llamador distingue ambos casos por
                `tiene_tool_use_block`.
                """
                json_bruto_tool_use = ""
                tiempo_inicio_intento = time.time()
                ultimo_log_en_segundo = 0.0
                with client.messages.stream(
                    model="claude-sonnet-5",
                    # FASE 2B (commit 3): subido de 48000 -- confirmado contra la
                    # documentación real del modelo que claude-sonnet-5 soporta hasta
                    # 128K tokens de salida en la API síncrona normal (la que usa este
                    # proyecto, no la Batch API). max_tokens es solo el TECHO de corte,
                    # no determina el costo -- se cobra por output_tokens realmente
                    # generados (ScoreAnalysis.output_tokens), así que subir el techo
                    # no le cuesta nada extra al usuario salvo que el modelo genere
                    # más contenido de verdad (lo que antes se hubiera cortado solo).
                    # 120000 deja margen de sobra bajo el techo real de 128000.
                    max_tokens=120000,
                    system=[
                        {
                            "type": "text",
                            "text": GUIA_ESTILO_ORQUESTAL,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    tools=[ORQUESTACION_TOOL],
                    tool_choice={"type": "tool", "name": "reportar_analisis_orquestal"},
                    messages=[
                        {"role": "user", "content": prompt}
                    ],
                ) as stream:
                    for event in stream:
                        # El SDK expone, además del evento crudo, un evento "input_json" con
                        # el fragmento de texto tal cual llegó — lo acumulamos nosotros mismos
                        # para poder parsearlo con json.loads estricto al final, en vez de
                        # confiar en el snapshot que arma el SDK internamente (ver más abajo).
                        if event.type == "input_json":
                            json_bruto_tool_use += event.partial_json
                        transcurrido = time.time() - tiempo_inicio_intento
                        if transcurrido - ultimo_log_en_segundo >= 20:
                            logger.info(
                                "orquestador_analizar: progreso stream (intento %d) -- %.0fs "
                                "transcurridos, %d caracteres acumulados en tool_use",
                                numero_intento, transcurrido, len(json_bruto_tool_use),
                            )
                            ultimo_log_en_segundo = transcurrido
                        # Heartbeat por cada evento del stream de Claude: con max_tokens=120000
                        # esto da tráfico constante durante todo el minuto y medio que puede
                        # tardar una obra grande.
                        yield json.dumps({"heartbeat": True}) + "\n"
                    message = stream.get_final_message()
                tiempo_intento = time.time() - tiempo_inicio_intento

                tokens_por_segundo = (
                    message.usage.output_tokens / tiempo_intento if tiempo_intento > 0 else None
                )
                logger.info(
                    "orquestador_analizar: intento %d completo -- %.1fs, output_tokens=%s, "
                    "tokens/seg=%s, stop_reason=%s, puntaje_obra=%s, instrumentos=%d, compases=%d",
                    numero_intento, tiempo_intento, message.usage.output_tokens,
                    f"{tokens_por_segundo:.1f}" if tokens_por_segundo is not None else "N/A",
                    message.stop_reason, puntaje_obra, len(parts), total_compases,
                )
                # FASE 2B (commit 3): confirmado el diagnóstico que venía TEMPORAL acá --
                # stop_reason == 'max_tokens' significa que el informe se cortó por
                # longitud, puede estar incompleto. Se loguea igual (dato útil para
                # calibrar max_tokens/el nivel de detalle pedido más adelante) y además
                # se surfacea explícitamente al usuario vía final_data['truncado'].
                logger.warning(
                    "orquestador_analizar: intento %d -- stop_reason=%s, tokens_entrada=%s, "
                    "tokens_salida=%s",
                    numero_intento, message.stop_reason, message.usage.input_tokens,
                    message.usage.output_tokens,
                )

                tool_use_block = next(
                    (block for block in message.content if block.type == "tool_use"),
                    None
                )
                if not tool_use_block:
                    return None, message, tiempo_intento, False, json_bruto_tool_use

                try:
                    # El SDK parsea el JSON del tool_use con partial_mode=True (tolerante
                    # a datos incompletos) incluso para el resultado final — con
                    # respuestas muy grandes (max_tokens=120000) esto puede dejar el resto
                    # del JSON crudo pegado como texto dentro de un campo de string (bug
                    # real encontrado: resumen_general con ~1000 caracteres y después el
                    # resto del objeto sin parsear). Usamos json.loads estricto sobre el
                    # texto crudo que acumulamos nosotros mismos del stream, y solo caemos
                    # al snapshot del SDK si por algún motivo no es JSON válido.
                    final_data = json.loads(json_bruto_tool_use)
                except (json.JSONDecodeError, ValueError) as e:
                    logger.warning(
                        "orquestador_analizar: intento %d -- json.loads estricto falló sobre "
                        "json_bruto_tool_use (%d caracteres): %s. Cayendo a "
                        "tool_use_block.input del SDK.",
                        numero_intento, len(json_bruto_tool_use), e,
                    )
                    final_data = tool_use_block.input

                if not _validar_forma_final_data(final_data, f'orquestador_analizar (intento {numero_intento})'):
                    # El string crudo completo (sin recortar) queda en el log -- para
                    # poder ubicar el defecto exacto después (ver
                    # scripts/diagnosticar_corrupcion.py) sin inflar la DB con él.
                    logger.error(
                        "orquestador_analizar: intento %d con forma inválida. "
                        "json_bruto_tool_use completo (%d caracteres): %s",
                        numero_intento, len(json_bruto_tool_use), json_bruto_tool_use,
                    )
                    return None, message, tiempo_intento, True, json_bruto_tool_use

                analysis.tiempo_generacion_segundos = tiempo_intento
                analysis.tokens_por_segundo = tokens_por_segundo
                return final_data, message, tiempo_intento, True, json_bruto_tool_use

            # PUNTO 2 del plan post-incidente id=27: si un intento da una
            # respuesta con tool_use_block pero forma inválida, se reintenta UNA
            # vez -- nunca a ciegas, solo si entra en
            # MARGEN_SEGURIDAD_REINTENTO_SEGUNDOS bajo
            # LIMITE_PROCESO_PYTHONANYWHERE_SEGUNDOS (ver esas constantes). Si
            # Claude no devolvió ningún tool_use_block, no se reintenta -- nunca
            # se reintentó esto históricamente, se mantiene así.
            tiempo_inicio_proceso_claude = time.time()
            final_data = None
            tiempo_ultimo_intento = 0.0
            tiene_tool_use_block = True
            intentos_realizados = 0
            for numero_intento in (1, 2):
                if numero_intento > 1:
                    tiempo_transcurrido = time.time() - tiempo_inicio_proceso_claude
                    if (tiempo_transcurrido + tiempo_ultimo_intento) >= (
                        LIMITE_PROCESO_PYTHONANYWHERE_SEGUNDOS - MARGEN_SEGURIDAD_REINTENTO_SEGUNDOS
                    ):
                        logger.warning(
                            "orquestador_analizar: se salta el reintento (intento %d) por falta "
                            "de margen de tiempo -- %.1fs transcurridos, el intento anterior "
                            "tardó %.1fs, límite del proceso %ds, margen de seguridad "
                            "configurado %ds.",
                            numero_intento, tiempo_transcurrido, tiempo_ultimo_intento,
                            LIMITE_PROCESO_PYTHONANYWHERE_SEGUNDOS, MARGEN_SEGURIDAD_REINTENTO_SEGUNDOS,
                        )
                        break
                    logger.warning(
                        "orquestador_analizar: reintentando (intento %d) tras forma inválida en "
                        "el intento anterior -- %.1fs transcurridos hasta ahora.",
                        numero_intento, tiempo_transcurrido,
                    )

                final_data, message, tiempo_ultimo_intento, tiene_tool_use_block, json_bruto_tool_use = yield from _un_intento_claude(numero_intento)
                intentos_realizados += 1
                truncado = message.stop_reason == 'max_tokens'

                if final_data is not None or not tiene_tool_use_block:
                    break
                # tool_use_block presente pero forma inválida -- el loop decide
                # arriba, en la próxima vuelta, si hay margen para reintentar.

            if final_data is None:
                if not tiene_tool_use_block:
                    final_data = {
                        "error": "Claude no devolvió un bloque tool_use.",
                        "raw_music_data": analysis_data,
                    }
                else:
                    logger.error(
                        "orquestador_analizar: no se logró una respuesta con forma válida "
                        "después de %d intento(s), no se cobra crédito.", intentos_realizados,
                    )
                    final_data = {
                        "error": "No pudimos generar el informe por un problema del lado de la IA. "
                                 "No se te cobró ningún crédito -- podés intentarlo de nuevo.",
                        "raw_music_data": analysis_data,
                    }
                analysis.analysis_data = final_data
                analysis.save()
                yield json.dumps({
                    'status': 'success',
                    'data': final_data,
                    'analysis_id': analysis.id,
                    'creditos_analisis': profile.creditos_analisis,
                    'creditos_bonus': profile.creditos_bonus,
                }) + "\n"
                return

            # TEMPORAL: diagnóstico del bug de resumen_general con JSON pegado al
            # final. Confirma si el marcador ya estaba en el texto crudo del stream
            # (bug del lado del modelo/generación) o si aparece recién después de
            # nuestro parseo (bug de nuestro lado). Sacar una vez confirmado.
            marcador = '"resumen_por_instrumento"'
            resumen = final_data.get('resumen_general') if isinstance(final_data, dict) else None
            if isinstance(resumen, str) and marcador in resumen:
                logger.warning(
                    "orquestador_analizar: BUG CONFIRMADO - resumen_general (%d "
                    "caracteres) contiene el marcador %r. ¿Presente también en "
                    "json_bruto_tool_use crudo (antes de parsear)?: %s",
                    len(resumen), marcador, marcador in json_bruto_tool_use,
                )

            # Limpieza defensiva: pase lo que pase con el ajuste de prompt, ningún
            # usuario final debe ver una fuga de JSON crudo en su reporte.
            if isinstance(resumen, str):
                resumen_limpio = _limpiar_fuga_json_en_resumen(resumen)
                if resumen_limpio != resumen:
                    logger.warning(
                        "orquestador_analizar: se recortó una fuga de JSON dentro de "
                        "resumen_general (de %d a %d caracteres).",
                        len(resumen), len(resumen_limpio),
                    )
                    final_data['resumen_general'] = resumen_limpio

            alertas_criticas_no_comentadas = []
            if isinstance(final_data, dict):
                _auditar_citas_duplicaciones(final_data.get('bloques'), duplicaciones_verificadas)
                _auditar_citas_ejecucion(final_data.get('bloques'), alertas_ejecucion_verificadas)
                # PUNTO I del reporte de bugs: identificadores internos (ej.
                # "intervalo_fijo") filtrándose tal cual en la prosa, sin traducir.
                _auditar_identificadores_con_guion_bajo(final_data)
                # PUNTO A del reporte de bugs: respaldo determinístico visible al
                # usuario -- si el modelo omitió por completo alguna alerta crítica
                # (sin citarla en ningún bloque), se muestra tal cual al final del
                # informe en vez de depender solo del log de auditoría.
                alertas_criticas_no_comentadas = detectar_alertas_criticas_no_comentadas(
                    final_data.get('bloques'), alertas_ejecucion_verificadas,
                )

            final_data['estadisticas_por_instrumento'] = estadisticas_por_instrumento
            final_data['alertas_viabilidad'] = alertas_viabilidad
            final_data['alertas_ejecucion'] = alertas_ejecucion
            final_data['alertas_criticas_no_comentadas'] = alertas_criticas_no_comentadas
            final_data['densidad_por_compas'] = densidad_por_compas
            final_data['truncado'] = truncado
            if version_de is not None:
                final_data['comparacion_version_anterior'] = comparar_versiones(version_de, parts)

            creditos_a_cobrar_efectivo = CREDITOS_SI_TRUNCADO if truncado else creditos_a_cobrar

            try:
                if creditos_a_cobrar_efectivo == 1:
                    consumir_credito_analisis(profile)
                elif creditos_a_cobrar_efectivo > 1:
                    consumir_creditos_analisis_multiple(profile, creditos_a_cobrar_efectivo)
                # == 0: no se cobra nada.
            except CreditosInsuficientesError:
                # Re-chequeo final por si el saldo cambió entre el aviso y esta
                # confirmación (otra pestaña, por ejemplo). Ya se pagó el costo de la
                # llamada a Claude, pero no se cobra ni se guarda como éxito.
                final_data = {"error": "No había créditos suficientes para completar este análisis.", "raw_music_data": analysis_data}
                analysis.analysis_data = final_data
                analysis.save()
                yield json.dumps({'status': 'error', 'message': 'No había créditos suficientes para completar este análisis.'}) + "\n"
                return

            profile.refresh_from_db()
            analysis.creditos_cobrados = creditos_a_cobrar_efectivo
            analysis.input_tokens = message.usage.input_tokens
            analysis.output_tokens = message.usage.output_tokens
            analysis.cache_creation_input_tokens = getattr(message.usage, 'cache_creation_input_tokens', None)
            analysis.cache_read_input_tokens = getattr(message.usage, 'cache_read_input_tokens', None)
        else:
            final_data = {
                "error": "Falta la variable de entorno ANT_TEST_API_KEY_2.",
                "raw_music_data": analysis_data
            }

        analysis.analysis_data = final_data
        analysis.save()

        yield json.dumps({
            'status': 'success',
            'data': final_data,
            'analysis_id': analysis.id,
            'creditos_analisis': profile.creditos_analisis,
            'creditos_bonus': profile.creditos_bonus,
        }) + "\n"

    except Exception as e:
        yield json.dumps({'status': 'error', 'message': str(e)}) + "\n"


@login_required
def orquestador_analizar(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == 'POST' and request.FILES.get('score_file'):
        if profile.creditos_analisis + profile.creditos_bonus <= 0:
            return JsonResponse({'status': 'error', 'message': 'No tenés créditos de análisis disponibles. Contactá al administrador.'}, status=403)

        score_file = request.FILES['score_file']
        name = request.POST.get('name', score_file.name)

        from .models import ScoreAnalysis
        version_de = None
        version_de_id = request.POST.get('version_de_id')
        if version_de_id:
            version_de = ScoreAnalysis.objects.filter(id=version_de_id, user=request.user).first()

        analysis = ScoreAnalysis.objects.create(
            user=request.user,
            name=name,
            score_file=score_file,
            version_de=version_de,
        )

        return StreamingHttpResponse(
            _generar_analisis_orquestacion(analysis, version_de, creditos_a_cobrar=1, omitir_chequeo_tamano=False),
            content_type='application/x-ndjson',
        )

    from .models import ScoreAnalysis
    analisis_previos = ScoreAnalysis.objects.filter(user=request.user).order_by('-created_at')[:20]

    return render(request, 'trainer/orquestador_analizar.html', {
        'creditos_analisis': profile.creditos_analisis,
        'creditos_bonus': profile.creditos_bonus,
        'analisis_previos': analisis_previos,
    })


@login_required
def orquestador_analizar_confirmado(request, analysis_id):
    """
    Segundo paso del flujo de obras grandes: el usuario ya vio el aviso de
    orquestador_analizar (status='confirmar') y decidió continuar. No recibe ni
    confía en ningún dato del cliente sobre tamaño/costo — solo el analysis_id, y
    todo lo demás (puntaje, créditos a cobrar) se re-deriva acá adentro.

    El .update() condicional "reclama" la fila antes de arrancar: si dos pestañas
    confirman el mismo analysis_id casi al mismo tiempo, solo una va a encontrar
    analysis_data todavía en NULL y afectar la fila — la otra recibe 0 filas
    actualizadas y devuelve 409 sin llegar a llamar a Claude ni cobrar nada.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import ScoreAnalysis
    reclamado = ScoreAnalysis.objects.filter(
        id=analysis_id, user=request.user, analysis_data__isnull=True
    ).update(analysis_data={})
    if not reclamado:
        return JsonResponse({'status': 'error', 'message': 'Este análisis ya fue confirmado o no existe.'}, status=409)

    analysis = get_object_or_404(ScoreAnalysis, id=analysis_id, user=request.user)

    return StreamingHttpResponse(
        _generar_analisis_orquestacion(analysis, analysis.version_de, creditos_a_cobrar=2, omitir_chequeo_tamano=True),
        content_type='application/x-ndjson',
    )


@login_required
def orquestador_historial(request):
    from .models import ScoreAnalysis
    analyses = ScoreAnalysis.objects.filter(user=request.user).order_by('-created_at')
    paginator = Paginator(analyses, 10)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'trainer/orquestador_historial.html', {'page_obj': page_obj})


@login_required
def orquestador_fragmento_edicion(request, analysis_id):
    from .models import ScoreAnalysis
    analysis = get_object_or_404(ScoreAnalysis, id=analysis_id, user=request.user)

    parte = request.GET.get('parte', '')
    accion_tipo = request.GET.get('accion_tipo')
    direccion = request.GET.get('direccion')

    try:
        compas_desde = int(request.GET.get('compas_desde'))
        compas_hasta = int(request.GET.get('compas_hasta'))
    except (TypeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'compas_desde y compas_hasta deben ser enteros.'}, status=400)

    if accion_tipo != 'transponer_octava':
        return JsonResponse({'status': 'error', 'message': f"accion_tipo inválido: '{accion_tipo}'. Solo 'transponer_octava' genera pentagrama comparado."}, status=400)

    if direccion not in ('arriba', 'abajo'):
        return JsonResponse({'status': 'error', 'message': f"direccion inválida para transponer_octava: '{direccion}'. Debe ser 'arriba' o 'abajo'."}, status=400)

    try:
        score = _parsear_score_descifrado(analysis.score_file)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo volver a leer el archivo original: {e}'}, status=500)

    tempos = score.recurse().getElementsByClass(music21.tempo.MetronomeMark)
    tempo_bpm = (tempos[0].number if tempos else None) or 100

    part = next((p for p in score.parts if p.partName == parte), None)
    if part is None:
        return JsonResponse({'status': 'error', 'message': f"La parte '{parte}' no existe en esta partitura."}, status=404)

    numeros_compas = [m.number for m in part.getElementsByClass(music21.stream.Measure)]
    if not numeros_compas:
        return JsonResponse({'status': 'error', 'message': f"La parte '{parte}' no tiene compases."}, status=404)

    min_compas, max_compas = min(numeros_compas), max(numeros_compas)
    if compas_desde > compas_hasta or compas_desde < min_compas or compas_hasta > max_compas:
        return JsonResponse({
            'status': 'error',
            'message': f"Rango de compases {compas_desde}-{compas_hasta} inválido. Esta parte va de {min_compas} a {max_compas}."
        }, status=400)

    try:
        original_xml, editado_xml, rango_mostrado = generar_fragmento_comparado(
            part, compas_desde, compas_hasta, accion_tipo, direccion, min_compas, max_compas
        )
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo generar el fragmento: {e}'}, status=500)

    return JsonResponse({
        'status': 'success',
        'original_musicxml': original_xml,
        'editado_musicxml': editado_xml,
        'tempo_bpm': tempo_bpm,
        'rango_mostrado_desde': rango_mostrado[0],
        'rango_mostrado_hasta': rango_mostrado[1],
    })


def _calcular_mapa_registros(estadisticas_por_instrumento):
    """Versión en Python (sin JS) del mapa de registros, para renderizarlo en el PDF."""
    entradas = {
        nombre: v for nombre, v in (estadisticas_por_instrumento or {}).items()
        if v.get('ambito_min_ps') is not None
    }
    if not entradas:
        return []

    global_min = min(v['ambito_min_ps'] for v in entradas.values())
    global_max = max(v['ambito_max_ps'] for v in entradas.values())
    rango = (global_max - global_min) or 1

    # Los tres valores se guardan como STRING ya formateado (f"{x:.2f}"), no como
    # float crudo -- bug real encontrado en producción: el template los interpola
    # directo en un atributo HTML (width="{{ item.width }}%"), y con el idioma
    # activo en español Django localiza el float con COMA decimal ("66,13").
    # xhtml2pdf hace float("66,13") al parsear ese ancho más adelante y explota
    # (ValueError). f"{x:.2f}" de Python nunca respeta locale (siempre usa '.'),
    # a diferencia de interpolar el float directo en el template -- por eso se
    # formatea ACÁ, no se deja para el template.
    mapa = []
    for nombre, v in entradas.items():
        left = round(((v['ambito_min_ps'] - global_min) / rango) * 100, 2)
        width = round(max(((v['ambito_max_ps'] - v['ambito_min_ps']) / rango) * 100, 1.5), 2)
        width = min(width, 100 - left)
        resto = round(100 - left - width, 2)
        mapa.append({
            'nombre': nombre, 'ambito': v['ambito'],
            'left': f"{left:.2f}", 'width': f"{width:.2f}", 'resto': f"{resto:.2f}",
        })
    return mapa


def _preparar_densidad_pdf(densidad_por_compas):
    """Precalcula la opacidad (0.0-1.0) de cada compás para el mapa de densidad del PDF.

    Igual que en _calcular_mapa_registros: se guarda como string ya formateado
    (f"{x:.2f}"), no como float crudo -- interpolado directo en un rgba(...) del
    template, un float localizado con coma ("0,75") produce CSS inválido con el
    idioma activo en español.
    """
    resultado = []
    for item in (densidad_por_compas or []):
        total = item.get('total_instrumentos') or 0
        opacidad = (item['instrumentos_activos'] / total) if total else 0
        resultado.append({'compas': item['compas'], 'opacidad': f"{opacidad:.2f}"})
    return resultado


def _preparar_alertas_ejecucion_pdf(alertas_ejecucion):
    """
    Versión para el PDF de `alertas_ejecucion` (FASE 2A/2B) -- faltaba por
    completo en el export, encontrado real en producción ("el PDF no se
    genera con toda la data del informe"): orquestador_render.js (el panel
    web) sí la mostraba desde que se agregó, pero orquestador_pdf.html nunca
    se tocó para incluirla. Mismo filtrado que hace renderAlertasEjecucion
    del lado del cliente (JS), hecho acá en Python porque Django templates no
    filtran listas por valor de un campo sin un filtro custom.
    """
    alertas_ejecucion = alertas_ejecucion or {}

    tramos_no_ok = []
    for t in alertas_ejecucion.get('tramos_aire', []):
        if t.get('nivel') == 'ok':
            continue
        umbral = t['umbral_critico'] if t.get('nivel') == 'critico' else t['umbral_aviso']
        tramos_no_ok.append({**t, 'umbral': umbral})

    saltos_con_octava = [s for s in alertas_ejecucion.get('saltos_melodicos', []) if s.get('cantidad_mayor_octava', 0) > 0]

    cruces = alertas_ejecucion.get('cruce_dinamica_registro', [])

    densidad_pico_por_instrumento = []
    for d in alertas_ejecucion.get('densidad_ritmica', []):
        picos = d.get('picos') or []
        if picos:
            pico_mas_denso = max(picos, key=lambda p: p['notas_por_segundo'])
            densidad_pico_por_instrumento.append({'instrumento': d['instrumento'], 'pico': pico_mas_denso})

    return {
        'tramos_aire': tramos_no_ok,
        'saltos_melodicos': saltos_con_octava,
        'cruce_dinamica_registro': cruces,
        'densidad_ritmica': densidad_pico_por_instrumento,
        'avisos': alertas_ejecucion.get('avisos', []),
    }


@login_required
def orquestador_exportar_pdf(request, analysis_id):
    from .models import ScoreAnalysis
    analysis = get_object_or_404(ScoreAnalysis, id=analysis_id, user=request.user)
    data = analysis.analysis_data or {}

    # FASE 2B (commit 2): resumen_por_instrumento ya no lleva cifras (se le
    # sacaron al modelo) -- se muestran acá, tomadas directo de
    # estadisticas_por_instrumento (el dato real). Django templates no hacen
    # lookup de dict por una CLAVE VARIABLE (r.instrumento) vía notación de
    # punto, así que se precomputa acá, mismo criterio que ya usa
    # curso_pdf.html para otros datos armados del lado de la vista.
    estadisticas = data.get('estadisticas_por_instrumento') or {}
    # Mismo incidente real que _bloques_validos (ver ahí el comentario
    # completo): resumen_por_instrumento/bloques de un informe truncado
    # pueden terminar siendo un string en vez de una lista. Acá
    # `isinstance(r, dict)` ya filtraba elementos sueltos malformados DENTRO
    # de la lista, pero nunca el caso de que el campo entero no sea una
    # lista -- `for r in "texto" or []:` itera carácter por carácter, y
    # `r.get(...)` sobre un carácter (un str) revienta con AttributeError.
    #
    # IMPORTANTE: el resultado se guarda en resumen_por_instrumento_pdf, una
    # variable NUEVA -- normalizar acá y seguir usando data['resumen_por_instrumento']
    # (el campo crudo, intacto, todavía el string corrupto si lo era) en el
    # template hubiera sido el mismo bug de data.bloques otra vez, solo que
    # a medio corregir: el template tiene que leer la lista YA normalizada,
    # nunca el campo crudo de `data` directamente.
    resumen_por_instrumento_pdf = _bloques_validos(
        data.get('resumen_por_instrumento'), 'orquestador_exportar_pdf', nombre_campo='resumen_por_instrumento',
    )
    for r in resumen_por_instrumento_pdf:
        if isinstance(r, dict):
            r['stats'] = estadisticas.get(r.get('instrumento'))

    # PUNTO D del reporte de bugs: sin esto, Helvetica (fuente default de
    # xhtml2pdf) dibuja ♭/♯/♮ como un cuadro negro -- mismo fix ya probado
    # en curso_exportar_pdf, ver el comentario grande en la función.
    _asegurar_fuente_unicode_pdf()

    # PUNTO critico encontrado en producción: el PDF nunca se descargaba,
    # quedaba colgado -- data.bloques (un string en vez de lista, mismo
    # incidente que _bloques_validos) se recorría CARÁCTER POR CARÁCTER
    # directo en el template ({% for bloque in data.bloques %}, sin ningún
    # chequeo de tipo), generando un <div class="bloque"> casi vacío por
    # cada carácter -- para un string de miles de caracteres, xhtml2pdf
    # tenía que maquetar miles de bloques degenerados y quedaba colgado
    # procesando el PDF indefinidamente, nunca tiraba una excepción (a
    # diferencia del caso de resumen_por_instrumento de arriba, que sí
    # crashea). Se normaliza ACÁ, antes de que el template lo vea, igual
    # que ya se hace para las 5 auditorías de _generar_analisis_orquestacion.
    bloques_pdf = _bloques_validos(data.get('bloques'), 'orquestador_exportar_pdf')

    html_string = render_to_string('trainer/orquestador_pdf.html', {
        'analysis': analysis,
        'data': data,
        'bloques_pdf': bloques_pdf,
        'resumen_por_instrumento_pdf': resumen_por_instrumento_pdf,
        'mapa_registros': _calcular_mapa_registros(data.get('estadisticas_por_instrumento')),
        'densidad_pdf': _preparar_densidad_pdf(data.get('densidad_por_compas')),
        'alertas_ejecucion_pdf': _preparar_alertas_ejecucion_pdf(data.get('alertas_ejecucion')),
    })

    buffer = io.BytesIO()
    pisa_status = pisa.CreatePDF(html_string, dest=buffer)
    if pisa_status.err:
        return JsonResponse({'status': 'error', 'message': 'No se pudo generar el PDF.'}, status=500)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    nombre_archivo = "".join(c for c in analysis.name if c.isalnum() or c in " ._-").strip() or "analisis"
    response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}.pdf"'
    return response


@login_required
def orquestador_historial_detalle(request, analysis_id):
    from .models import ScoreAnalysis
    analysis = get_object_or_404(ScoreAnalysis, id=analysis_id, user=request.user)
    return render(request, 'trainer/orquestador_historial_detalle.html', {'analysis': analysis})


@login_required
def orquestador_generar_link(request, analysis_id):
    from .models import ScoreAnalysis
    analysis = get_object_or_404(ScoreAnalysis, id=analysis_id, user=request.user)

    if not analysis.share_token:
        analysis.share_token = secrets.token_urlsafe(32)
        analysis.save(update_fields=['share_token'])

    url_publica = request.build_absolute_uri(
        reverse('orquestador_publico', kwargs={'token': analysis.share_token})
    )
    return JsonResponse({'status': 'success', 'url': url_publica})


@login_required
def orquestador_revocar_link(request, analysis_id):
    from .models import ScoreAnalysis
    analysis = get_object_or_404(ScoreAnalysis, id=analysis_id, user=request.user)
    analysis.share_token = None
    analysis.save(update_fields=['share_token'])
    return JsonResponse({'status': 'success'})


def orquestador_publico(request, token):
    from .models import ScoreAnalysis
    analysis = get_object_or_404(ScoreAnalysis, share_token=token)
    return render(request, 'trainer/orquestador_publico.html', {'analysis': analysis})


def _notas_piano_para_ejercicio(score):
    """
    Extrae, de todas las partes del score, cada altura sonando: pitch, duración,
    compás y offset global en beats (necesario para alimentar AudioEngine.playSequence
    en el frontend). Recorre TODAS las partes, no solo la primera — un piano a dos
    manos se parsea en music21 como dos PartStaff independientes (uno por mano), no
    como un único Part; quedarse con parts[0] pierde la mano izquierda entera.

    Simplificaciones deliberadas para v1: las notas ligadas entre compases quedan
    como chips separados por segmento en vez de fusionarse (fusionar cadenas de
    ligaduras suma bastante lógica para un beneficio mayormente cosmético — el
    ejercicio es sobre elegir qué instrumento toca cada altura, no sobre articulación
    fina).

    Las grace notes (duration.isGrace, no solo quarterLength==0 — es el atributo
    explícito de music21 para esto) no se asignan individualmente: ningún orquestador
    separa un adorno de la nota que decora. En vez de descartarlas, se guardan en un
    buffer por compás y se adjuntan como campo 'graces' a TODAS las alturas del
    siguiente grupo de notas reales (si ese grupo es un acorde, así el ornamento viaja
    sin importar cuál de sus alturas termine asignada). El buffer se reinicia por
    compás — graces colgando al final de un compás sin nota real que las siga se
    descartan (caso borde raro).
    """
    notas = []
    contador = 0
    for indice_parte, part in enumerate(score.parts):
        for m in part.getElementsByClass(music21.stream.Measure):
            graces_pendientes = []
            for el in m.recurse().notes:
                if isinstance(el, music21.chord.Chord):
                    pitches = el.pitches
                elif isinstance(el, music21.note.Note):
                    pitches = [el.pitch]
                else:
                    continue

                if el.duration.isGrace:
                    # duration.type preserva la figura notada (ej. 'eighth') incluso
                    # siendo grace (quarterLength siempre 0) — hace falta para que la
                    # grace generada no caiga al default de music21 ('quarter') al
                    # reconstruirla, que renderizaba distinto al original.
                    for p in pitches:
                        graces_pendientes.append({'pitch': p.nameWithOctave, 'ps': p.ps, 'tipo': el.duration.type})
                    continue

                duracion = el.duration.quarterLength
                if duracion == 0:
                    continue

                offset_global = el.getOffsetInHierarchy(part)
                graces_para_este_grupo = graces_pendientes
                graces_pendientes = []
                for p in pitches:
                    contador += 1
                    notas.append({
                        'id': f'n{contador}',
                        'compas': m.number,
                        'offset': offset_global,
                        'duracion_ql': duracion,
                        'pitch': p.nameWithOctave,  # nombre en inglés — lo espera AudioEngine.noteToMidiStr
                        'pitch_solfeo': _a_solfeo(p.nameWithOctave),  # solo para mostrar en el chip
                        'ps': p.ps,
                        'graces': graces_para_este_grupo,
                        # Índice de score.parts (0=mano derecha/pentagrama superior,
                        # 1=mano izquierda/inferior en un piano a dos manos) -- lo usa el
                        # ejercicio libre para no dejar que una selección de rango
                        # (Shift+click) cruce de un pentagrama a otro (ver
                        # orquestacion_libre_ejercicio.html, alternarSeleccion).
                        'parte': indice_parte,
                    })

    notas.sort(key=lambda n: (n['offset'], -n['ps']))
    return notas


@login_required
def orquestacion_ejercicio_lista(request):
    from .models import FragmentoOrquestacion
    fragmentos = FragmentoOrquestacion.objects.filter(activo=True).order_by('-created_at')
    return render(request, 'trainer/orquestacion_ejercicio_lista.html', {'fragmentos': fragmentos})


# Mismos tonos que los tokens --primary/--slate/--ochre/--green/--brown de
# static/css/gabinete.css (rediseño "Gabinete de estudio") -- estos 5 colores se usan
# como literales de pincel, no vía CSS, no hay forma de que Python lea las custom
# properties, así que quedan sincronizados a mano igual que COLOR_NOTA_EDITADA más
# arriba. Tienen que seguir siendo distinguibles entre sí Y del rojo de "nota editada"
# del analizador (#c9433f).
ZONAS_EJERCICIO_ORQUESTACION = [
    {'nombre': 'Violín I', 'color': '#6b3550', 'rango_key': 'Violín'},
    {'nombre': 'Violín II', 'color': '#3f5a6b', 'rango_key': 'Violín'},
    {'nombre': 'Viola', 'color': '#b5822e', 'rango_key': 'Viola'},
    {'nombre': 'Violonchelo', 'color': '#4b6b52', 'rango_key': 'Violonchelo'},
    {'nombre': 'Contrabajo', 'color': '#8c5a3f', 'rango_key': 'Contrabajo'},
]


# Ejercicio de pintado (click, 5 zonas de cuerdas fijas) DESACTIVADO a pedido explícito
# del usuario -- se reemplazó por el ejercicio libre (drag-and-drop, instrumentos
# abiertos) como única opción. Deliberadamente NO se borra nada del código/vistas/
# templates -- ver las 3 vistas de abajo (orquestacion_ejercicio/_datos/_generar), cada
# una corta temprano si este flag es False. Reactivar = volver este flag a True y
# descomentar el link en orquestacion_ejercicio_lista.html, nada más.
EJERCICIO_PINTADO_HABILITADO = False


@login_required
def orquestacion_ejercicio(request, fragmento_id):
    if not EJERCICIO_PINTADO_HABILITADO:
        return redirect('orquestacion_ejercicio_lista')
    from .models import FragmentoOrquestacion
    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)
    return render(request, 'trainer/orquestacion_ejercicio.html', {
        'fragmento': fragmento,
        'rangos_comodos_data': _serializar_rangos_comodos(),
        'zonas_data': ZONAS_EJERCICIO_ORQUESTACION,
    })


@login_required
def orquestacion_ejercicio_archivo(request, fragmento_id):
    """
    Sirve el contenido crudo del archivo (.musicxml/.xml/.mxl) para que OSMD lo
    cargue en el navegador. Deliberadamente NO se resuelve vía MEDIA_URL directo:
    en PythonAnywhere los archivos de media se sirven por fuera de Django, sin pasar
    por @login_required — serviría este fragmento "curado" a cualquiera con la URL,
    inconsistente con que el resto del ejercicio exige sesión. Tampoco se convierte
    a texto acá — se le pasan los bytes tal cual a OSMD, que ya sabe distinguir XML
    plano de .mxl comprimido, en vez de duplicar esa lógica en el servidor.
    """
    from .models import FragmentoOrquestacion
    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)

    extension = pathlib.Path(fragmento.archivo.name).suffix.lower()
    content_type = 'application/vnd.recordare.musicxml' if extension == '.mxl' else 'application/vnd.recordare.musicxml+xml'

    return FileResponse(
        fragmento.archivo.open('rb'),
        content_type=content_type,
        filename=fragmento.archivo.name,
    )


def _serializar_instrumentos_habilitados(queryset):
    """
    InstrumentoHabilitadoOrquestacion -> lista JSON-friendly para el ejercicio libre,
    con el rango cómodo (min_ps/max_ps, en pitch ESCRITO, reusando
    _serializar_rangos_comodos()), el ajuste de transposición (ver
    _ajuste_escrito_semitonos) y la familia orquestal (ver INSTRUMENTOS_ORQUESTACION_INFO)
    ya resueltos -- el frontend no parsea nombres de nota ni sabe nada de transposición,
    solo hace `nb.ps + 12*octava + ajuste_escrito_semitonos` contra min_ps/max_ps, mismo
    criterio de "toda la música-matemática vive en Python" que el resto del sitio.
    `familia` es lo que usan los botones de sección (Cuerdas/Vientos/Bronces) para
    decidir qué atriles mostrar u ocultar.
    """
    rangos = _serializar_rangos_comodos()
    return [
        {
            'id': inst.id,
            'nombre': inst.nombre,
            'clave_rango': inst.clave_rango,
            'familia': INSTRUMENTOS_ORQUESTACION_INFO[inst.clave_rango]['familia'],
            'min_ps': rangos[inst.clave_rango]['min_ps'],
            'max_ps': rangos[inst.clave_rango]['max_ps'],
            'ajuste_escrito_semitonos': _ajuste_escrito_semitonos(inst.clave_rango),
        }
        for inst in queryset
    ]


@login_required
def orquestacion_libre_ejercicio(request, fragmento_id):
    """
    Ejercicio de orquestación LIBRE (drag-and-drop, instrumentos abiertos) -- misma
    pieza (FragmentoOrquestacion) que el ejercicio de pintado, pero instrumentos
    configurables desde el admin (InstrumentoHabilitadoOrquestacion) en vez de las
    5 zonas de cuerdas fijas. El frontend agrupa/filtra qué atriles mostrar por
    `familia` (Cuerdas/Vientos/Bronces, ya incluida en cada entrada de
    `instrumentos_data` -- ver _serializar_instrumentos_habilitados), sin necesitar
    otro viaje al servidor -- ya no hay un mecanismo de presets curados por separado
    (se eliminó PresetInstrumentacion: los botones de sección lo reemplazan).

    `asignaciones_guardadas` trae el último progreso guardado por este alumno para
    este fragmento (ver ProgresoOrquestacionLibre/orquestacion_libre_ejercicio_guardar),
    o `null` si todavía no guardó nada -- el frontend lo usa para restaurar el estado
    al cargar la página, en vez de arrancar siempre en blanco.
    """
    from .models import FragmentoOrquestacion, InstrumentoHabilitadoOrquestacion, ProgresoOrquestacionLibre

    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)
    instrumentos = InstrumentoHabilitadoOrquestacion.objects.filter(activo=True)
    progreso = ProgresoOrquestacionLibre.objects.filter(user=request.user, fragmento=fragmento).first()

    return render(request, 'trainer/orquestacion_libre_ejercicio.html', {
        'fragmento': fragmento,
        'instrumentos_data': _serializar_instrumentos_habilitados(instrumentos),
        'asignaciones_guardadas': progreso.asignaciones if progreso else None,
    })


@login_required
def cursos_list(request):
    from .models import Curso
    from pagos.access import tiene_acceso
    # No filtra por idioma: el contenido bilingüe vive DENTRO de cada
    # BloqueContenido (ver texto_markdown_en/etc. en models.py), no en filas de
    # Curso separadas por idioma -- un curso activo se lista para cualquier
    # idioma de sesión, cada bloque muestra su propio texto ES/EN al abrirlo.
    # Vitrina: TODOS los cursos activos se listan siempre (candado o no) --
    # bloqueado se calcula acá, una sola vez, vía pagos.access.tiene_acceso
    # (nunca leyendo es_gratuito/CompraIndividual/Suscripcion directo), para
    # que la plantilla solo tenga que pintar un ícono, no decidir acceso.
    cursos = list(Curso.objects.filter(activo=True))
    for curso in cursos:
        curso.bloqueado = not tiene_acceso(request.user, curso=curso)
    return render(request, 'trainer/cursos_list.html', {'cursos': cursos})


@login_required
def curso_detail(request, curso_id):
    from .models import Curso, Tema
    from pagos.access import tema_es_accesible
    curso = get_object_or_404(Curso, id=curso_id, activo=True)
    # Vitrina también acá: título/descripción/temario se ven siempre, incluso
    # si el usuario no tiene acceso a nada del curso -- cada Tema individual
    # lleva su propio candado (grado.temas_para_mostrar, calculado una vez acá
    # vía tema_es_accesible, mismo motivo que arriba). El link de un Tema
    # bloqueado sigue apuntando a tema_detail normal: esa vista es la que de
    # verdad hace cumplir el acceso (ver ahí) y muestra la pantalla de acceso
    # requerido -- no hace falta una URL ni una decisión de ruteo aparte acá.
    grados = list(curso.grados.filter(activo=True))
    # El botón "Descargar PDF" se bloquea si no hay NINGÚN Tema de tipo
    # Lectura accesible -- el PDF del libro solo incluye ese tipo (ver
    # curso_exportar_pdf), así que un Tema de Práctica accesible no cuenta
    # acá aunque sí cuente para el candado de cada fila de más arriba.
    pdf_habilitado = False
    for grado in grados:
        temas = list(grado.temas.filter(activo=True))
        for tema in temas:
            tema.bloqueado = not tema_es_accesible(request.user, tema)
            if not tema.bloqueado and tema.tipo == Tema.TIPO_LECTURA:
                pdf_habilitado = True
        grado.temas_para_mostrar = temas
    return render(request, 'trainer/curso_detail.html', {
        'curso': curso, 'grados': grados, 'pdf_habilitado': pdf_habilitado,
    })


_FUENTE_UNICODE_PDF_REGISTRADA = False


def _asegurar_fuente_unicode_pdf():
    """
    Registra DejaVu Sans (bundlada con matplotlib, ya instalado por music21 --
    copia propia en static/fonts/, ver la licencia ahí al lado) para que
    curso_pdf.html pueda usarla por nombre -- es la única fuente a mano que
    confirmamos que cubre ♭/♯/♮ (U+266D/E/F); Helvetica (la fuente default de
    xhtml2pdf/reportlab) sólo cubre Latin-1/WinAnsi y los dibuja como cuadro
    negro.

    A propósito NO vía @font-face en el CSS: confirmado (probando contra la
    librería real) que ese mecanismo de xhtml2pdf pasa el archivo por un
    NamedTemporaryFile que abre una vez para escribir los bytes y vuelve a
    abrir por nombre para que reportlab lo lea -- Windows no permite reabrir
    así un archivo que ya está abierto (PermissionError), aunque en el
    servidor real (Linux) sí funcionaría. Registrar la fuente acá, directo
    con reportlab.pdfmetrics, nunca pasa por esa ruta -- portable a
    cualquier SO, y ya verificado visualmente que los glifos salen bien.

    xhtml2pdf resuelve `font-family` contra SU PROPIO diccionario interno
    (pisaContext.fontList, una copia de las 14 fuentes base), no contra el
    registro global de reportlab -- por eso además de registrar la fuente
    hay que parchar pisaContext.__init__ para que la sepa reconocer por
    nombre. Parche a nivel de módulo, aplicado una sola vez por proceso
    (idempotente) -- mismo espíritu que los parches de prototype ya usados
    del lado del cliente (ver tema_detail.html) para casos donde una
    librería de terceros no expone un flag para algo que sí soporta
    internamente.
    """
    global _FUENTE_UNICODE_PDF_REGISTRADA
    if _FUENTE_UNICODE_PDF_REGISTRADA:
        return
    _FUENTE_UNICODE_PDF_REGISTRADA = True

    from django.contrib.staticfiles import finders
    ruta_fuente = finders.find('fonts/DejaVuSans.ttf')
    if not ruta_fuente:
        logger.warning('[cursos] No se encontró static/fonts/DejaVuSans.ttf -- el PDF va a caer a Helvetica (♭/♯/♮ salen como cuadro negro).')
        return

    try:
        from reportlab.pdfbase.pdfmetrics import registerFont, registerFontFamily
        from reportlab.pdfbase.ttfonts import TTFont
        import xhtml2pdf.context as xhtml2pdf_context

        registerFont(TTFont('DejaVuSans', ruta_fuente))
        registerFontFamily('DejaVuSans', normal='DejaVuSans', bold='DejaVuSans', italic='DejaVuSans', boldItalic='DejaVuSans')

        init_original = xhtml2pdf_context.pisaContext.__init__

        def init_con_fuente_unicode(self, *args, **kwargs):
            init_original(self, *args, **kwargs)
            self.fontList['dejavusans'] = 'DejaVuSans'

        xhtml2pdf_context.pisaContext.__init__ = init_con_fuente_unicode
    except Exception:
        logger.exception('[cursos] No se pudo registrar la fuente Unicode para el PDF del curso -- va a caer a Helvetica.')


_LIMITE_95_IMAGENES_PDF_NEUTRALIZADO = False


def _neutralizar_limite_95_imagenes_pdf():
    """
    Un <img> suelto (como la tapa/contratapa, sin align) no se dibuja
    como flowable independiente -- xhtml2pdf lo mete como un "glifo"
    inline dentro de un Paragraph (ABag con kind="img", ver
    pisaTagIMG.start en tags.py), y es PmlParagraph._calcImageMaxSizes
    (xhtml2pdf_reportlab.py) el que decide su tamaño final, no
    PmlImage.wrap(). ESA función hardcodea MAX_IMAGE_RATIO=0.95
    ("XXX 99% because 100% do not work...", comentario del propio
    autor de la librería): recorta la altura a como máximo el 95% del
    alto disponible del frame, y como aplica ese mismo factor también
    al ancho (para no deformar la proporción), termina encogiendo
    ambas dimensiones -- confirmado con un PDF mínimo que, aun con
    width/height explícitos en cm que calzan exacto con la hoja A4 y
    margin:0, la imagen salía al 95% (bordes blancos alrededor, el bug
    que reportó el usuario para tapa/contratapa). No hay forma de
    esquivarlo desde CSS/HTML -- es un tope matemático dentro de esa
    función, ninguna combinación de tamaños lo evita. Se neutraliza acá
    en vez de en el import de xhtml2pdf porque sólo hace falta para el
    PDF de cursos.

    Afecta a TODAS las imágenes del documento, no sólo tapa/contratapa
    -- aceptable porque el resto del contenido (partituras, bloques
    IMAGEN) ya vive dentro de frames con margen de página real
    (2.2cm/1.8cm), así que perder el 5% de colchón adicional ahí no
    produce ningún desborde visible.
    """
    global _LIMITE_95_IMAGENES_PDF_NEUTRALIZADO
    if _LIMITE_95_IMAGENES_PDF_NEUTRALIZADO:
        return
    _LIMITE_95_IMAGENES_PDF_NEUTRALIZADO = True

    try:
        import xhtml2pdf.xhtml2pdf_reportlab as xhtml2pdf_reportlab
        xhtml2pdf_reportlab.MAX_IMAGE_RATIO = 1.0
    except Exception:
        logger.exception('[cursos] No se pudo neutralizar el límite de 95%% de imágenes del PDF del curso -- la tapa/contratapa pueden salir con bordes blancos.')


_BORDE_FANTASMA_PARRAFOS_PDF_NEUTRALIZADO = False


def _neutralizar_borde_fantasma_parrafos_pdf():
    """
    Con MAX_IMAGE_RATIO ya neutralizado (ver arriba), la tapa/contratapa
    seguía quedando ~1-2pt corta de cada borde -- confirmado con un
    PDF mínimo instrumentado: xhtml2pdf.context.getParaFrag() hardcodea
    frag.borderWidth=1 (y los 4 borderXxxWidth que derivan de ahí) como
    valor INICIAL de cualquier fragmento de texto/párrafo, exista o no
    un border real en el CSS (border-style/color quedan en None, así
    que nunca se dibuja nada -- es puramente un ancho "fantasma" que
    sigue afectando el layout). PmlParagraph.wrap() resta ese ancho del
    espacio disponible ANTES de calcular el tamaño de una imagen inline
    (ver _neutralizar_limite_95_imagenes_pdf) -- de ahí el margen
    residual en la tapa, aunque nunca se vea ningún borde real en el
    PDF.

    Llevarlo a 0 exacto rompe: confirmado que una tapa/contratapa con
    CERO margen de ningún tipo (border fantasma en 0 Y MAX_IMAGE_RATIO
    en 1.0 a la vez) hace que reportlab detecte un "overflow" por un
    error de redondeo de punto flotante (la imagen calza *justo* al
    límite del frame) y rompe con un TypeError interno al intentar
    loguear qué flowable desbordó -- un bug de la propia librería al
    reportar el error, no algo que podamos manejar nosotros. 0.15pt
    (~0.05mm, imperceptible en cualquier impresión) se probó estable en
    5 corridas seguidas sin el error -- el umbral real está entre 0.05
    y 0.1, así que 0.15 deja margen de sobra.

    Igual que el parche de arriba, afecta a TODO el documento (cualquier
    párrafo arranca con este borde fantasma) -- inofensivo para texto
    normal: sólo cambia en centésimas de punto el ancho disponible para
    el salto de línea, invisible a simple vista.
    """
    global _BORDE_FANTASMA_PARRAFOS_PDF_NEUTRALIZADO
    if _BORDE_FANTASMA_PARRAFOS_PDF_NEUTRALIZADO:
        return
    _BORDE_FANTASMA_PARRAFOS_PDF_NEUTRALIZADO = True

    try:
        import xhtml2pdf.context as xhtml2pdf_context
        getParaFrag_original = xhtml2pdf_context.getParaFrag

        def getParaFrag_sin_borde_fantasma(style):
            frag = getParaFrag_original(style)
            frag.borderWidth = 0.15
            frag.borderLeftWidth = frag.borderRightWidth = 0.15
            frag.borderTopWidth = frag.borderBottomWidth = 0.15
            return frag

        xhtml2pdf_context.getParaFrag = getParaFrag_sin_borde_fantasma
    except Exception:
        logger.exception('[cursos] No se pudo neutralizar el borde fantasma de párrafos del PDF del curso -- la tapa/contratapa pueden quedar con un margen residual.')


def _resolver_paginas_indice(pdf_bytes, grados):
    """
    Segunda pieza del índice con número de página (ver el comentario
    grande en curso_pdf.html sobre por qué es una segunda pasada propia y
    no <pdf:toc>/multiBuild): a partir de los bytes de un PDF YA
    generado en una primera pasada (sin números todavía), devuelve un
    dict {'grado-<id>': pagina, 'tema-<id>': pagina} leyendo con pypdf a
    qué página de verdad cayó cada anotación /Dest del propio índice.

    xhtml2pdf NO registra <a name="x"> como "named destination" real
    (confirmado: reader.named_destinations da un dict vacío) -- en
    cambio cada <a href="#x"> del índice genera una anotación /Link con
    su propio /Dest = [IndirectObject(pagina), '/XYZ', ...] apuntando
    directo al objeto de página (confirmado leyendo esa estructura con
    pypdf). No hace falta resolver por nombre: alcanza con juntar esas
    anotaciones EN ORDEN DE DOCUMENTO (recorriendo page.get('/Annots') de
    cada página, de principio a fin) y emparejarlas 1 a 1 contra este
    mismo recorrido de grados/temas -- es exactamente el mismo orden en
    que curso_pdf.html genera las entradas del índice, porque ambos
    recorridos vienen del mismo `grados` con el mismo
    `grado.temas_activos` ya calculado. Esto asume que el índice es la
    ÚNICA fuente de links internos (<a href="#...">, con /Dest) del
    documento -- si alguna vez se agrega otro link interno en otro lado
    del PDF, este emparejamiento por orden se corre y hay que revisarlo.
    """
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))

    destinos = []
    for pagina_pdf in reader.pages:
        for anotacion in (pagina_pdf.get('/Annots') or []):
            objeto = anotacion.get_object()
            dest = objeto.get('/Dest')
            if dest:
                destinos.append(dest)

    referencias_por_pagina = {pagina_pdf.indirect_reference: i + 1 for i, pagina_pdf in enumerate(reader.pages)}

    paginas = {}
    i = 0
    for grado in grados:
        if i < len(destinos):
            paginas[f'grado-{grado.id}'] = referencias_por_pagina.get(destinos[i][0])
            i += 1
        for tema in grado.temas_activos:
            if i < len(destinos):
                paginas[f'tema-{tema.id}'] = referencias_por_pagina.get(destinos[i][0])
                i += 1
    return paginas


_PDF_EXPORT_LIMITE = 3
_PDF_EXPORT_VENTANA_SEGUNDOS = 10 * 60  # 10 minutos


def _demasiadas_exportaciones_pdf(user):
    """
    Rate limit simple por usuario para curso_exportar_pdf -- protege la
    única parte realmente cara de este flujo (el render de xhtml2pdf +
    decodificar potencialmente varios MB de imágenes en base64) contra un
    cliente (un click repetido, o un script) disparando muchas generaciones
    seguidas. No se aplica a curso_exportar_pdf_temas (el listado de Temas a
    capturar): es una query liviana, de sólo lectura, que no justifica su
    propio contador -- limitar únicamente la vista que hace el trabajo
    pesado alcanza.

    Usa el cache de Django (ventana fija vía cache.incr, con el típico
    fallback a cache.set si la clave todavía no existe o expiró -- incr()
    tira ValueError en ese caso). No hay backend de cache configurado
    explícitamente en settings.py, así que esto corre sobre el LocMemCache
    por default -- en memoria, por proceso. Alcanza para el único worker que
    corre hoy en PythonAnywhere; si el sitio pasara a correr con más de un
    worker, este contador dejaría de estar compartido entre ellos (cada uno
    contaría por su cuenta, permitiendo más exportaciones de las pensadas)
    -- el día que eso importe, pasar a un backend de cache compartido
    (archivos o Redis) alcanza, sin tocar esta función.
    """
    from django.core.cache import cache
    clave = 'pdf_export_rate:%d' % user.id
    try:
        conteo = cache.incr(clave)
    except ValueError:
        cache.set(clave, 1, timeout=_PDF_EXPORT_VENTANA_SEGUNDOS)
        conteo = 1
    return conteo > _PDF_EXPORT_LIMITE


@login_required
def curso_exportar_pdf_temas(request, curso_id):
    """
    Lista de URLs de Tema (JSON, GET) que curso_detail.html visita en un
    iframe oculto para pre-renderizar cada partitura antes de pedir el PDF
    (ver curso_exportar_pdf) -- mismo filtro de Temas de tipo Lectura que
    ese endpoint (ver ahí el porqué de excluir Práctica), calculado acá una
    sola vez para que el frontend no tenga que reimplementar la regla.

    También filtra por tema_es_accesible() -- mismo criterio que
    curso_exportar_pdf, para que el capturador del frontend nunca visite
    (ni de paso, en el iframe oculto) un Tema que el PDF final va a excluir
    igual. No devuelve 403 si el curso entero queda sin ningún Tema
    accesible -- es solo una lista de soporte para el capturador, que ya
    tolera una lista vacía (no hay nada que precapturar); curso_exportar_pdf
    es quien decide si hay que mostrar la pantalla de acceso requerido.
    """
    from .models import Curso, Tema
    from pagos.access import tema_es_accesible
    curso = get_object_or_404(Curso, id=curso_id, activo=True)
    temas = (
        Tema.objects.filter(grado__curso=curso, grado__activo=True, activo=True, tipo=Tema.TIPO_LECTURA)
        .select_related('grado')
    )
    urls = [
        reverse('tema_detail', args=[curso.id, tema.grado.numero, tema.slug])
        for tema in temas if tema_es_accesible(request.user, tema)
    ]
    return JsonResponse({'urls': urls})


@login_required
def curso_exportar_pdf(request, curso_id):
    """
    PDF con el contenido de Texto, Imagen y Ejemplo de partitura/Partitura
    pantalla dividida de todo el curso, en el idioma activo (mismas
    properties _mostrado/_mostrada que tema_detail -- cero lógica de idioma
    nueva). Generado en el momento en cada pedido, mismo patrón que
    orquestador_exportar_pdf -- sin cachear nada, así que siempre refleja el
    contenido actual (decisión explícita: no hay hoy sistema de compra/
    versionado en el sitio que justifique guardar una versión fija).

    Las partituras NO se renderizan del lado del servidor -- no hay motor de
    notación instalado (music21 no dibuja notación, sólo la analiza). En
    cambio, curso_detail.html hace un pase previo: carga cada Tema del curso
    en un iframe oculto (reutilizando tal cual el mismo OSMD/construirSeccionesXml
    que ya renderiza esas partituras en la página normal), convierte cada
    <svg> resultante a PNG vía canvas, y manda todo junto acá por POST antes
    de pedir el PDF -- por eso esta vista acepta POST con un body
    {"imagenes": {"<bloqueId>": ["data:image/png;base64,...", ...], "<bloqueId>-izquierda": [...], "<bloqueId>-derecha": [...]}}.
    Sigue aceptando GET (sin imágenes) como resguardo si el JS falla o está
    desactivado -- un PDF sin las partituras es mejor que ningún PDF.

    Temas de tipo Práctica quedan afuera a propósito: son ejercicios
    interactivos server-locked, no tiene sentido "leerlos" en un libro.
    Práctica (el bloque, no el Tema) y Video siguen afuera por el mismo
    motivo que siempre: un link a un ejercicio o un video no tiene sentido
    incrustado en un PDF.

    Rate-limited por usuario (ver _demasiadas_exportaciones_pdf) -- aplica
    tanto a GET como a POST, antes de hacer cualquier trabajo: ambos disparan
    el mismo render caro de xhtml2pdf, GET simplemente lo hace sin imágenes.

    Portada/contratapa (Curso.pdf_portada/pdf_contratapa) y páginas de texto
    libre antes del índice o al final del libro (CursoPdfPagina, ver
    modelo) son todas opcionales y se configuran por Curso desde el Admin.
    El índice (Grado → Tema) se arma en curso_pdf.html con links internos
    (<a name>/<a href="#...">), SIN números de página a propósito -- ver el
    comentario grande en ese template sobre por qué este proyecto evita el
    tag <pdf:toc> nativo de xhtml2pdf (fuerza multiBuild, confirmado
    no-determinístico en la práctica).
    """
    from django.utils.translation import gettext as _
    from .models import Curso, CursoPdfPagina, Tema, BloqueContenido
    from .services import render_markdown_seguro
    from pagos.access import tema_es_accesible

    if _demasiadas_exportaciones_pdf(request.user):
        return HttpResponse(
            _('Ya generaste varios PDFs en poco tiempo. Esperá unos minutos y probá de nuevo.'),
            status=429, content_type='text/plain; charset=utf-8',
        )

    curso = get_object_or_404(Curso, id=curso_id, activo=True)

    # Gate de acceso ANTES de cualquier trabajo pesado (fuentes, dos pasadas
    # de xhtml2pdf): el PDF solo puede incluir temas a los que el usuario
    # realmente tiene acceso (mismo tema_es_accesible() que tema_detail), y
    # si no queda ninguno, es la misma pantalla de acceso requerido que el
    # resto del sitio -- nunca un PDF vacío ni un 500. Se resuelve una sola
    # vez acá y se reutiliza más abajo para no recorrer dos veces la misma
    # lista de Temas.
    temas_lectura_accesibles_por_grado = {}
    hay_algun_tema_accesible = False
    for grado in curso.grados.filter(activo=True):
        temas = [
            t for t in grado.temas.filter(activo=True, tipo=Tema.TIPO_LECTURA)
            if tema_es_accesible(request.user, t)
        ]
        temas_lectura_accesibles_por_grado[grado.id] = temas
        if temas:
            hay_algun_tema_accesible = True
    if not hay_algun_tema_accesible:
        return render(request, 'pagos/acceso_requerido.html', {'curso': curso}, status=403)

    _asegurar_fuente_unicode_pdf()
    _neutralizar_limite_95_imagenes_pdf()
    _neutralizar_borde_fantasma_parrafos_pdf()

    imagenes_partitura = {}
    if request.method == 'POST':
        try:
            cuerpo = json.loads(request.body or b'{}')
            imagenes_partitura = cuerpo.get('imagenes') or {}
        except (ValueError, TypeError):
            imagenes_partitura = {}

    # Portada/contratapa/créditos/cierre (ver CursoPdfPagina) -- rutas de
    # disco directas, el render corre en el mismo proceso, mismo patrón ya
    # usado acá abajo para bloque.imagen_pdf_path.
    portada_path = curso.pdf_portada_mostrada.path if curso.pdf_portada_mostrada else None
    contratapa_path = curso.pdf_contratapa_mostrada.path if curso.pdf_contratapa_mostrada else None
    paginas_creditos = list(curso.paginas_pdf.filter(ubicacion=CursoPdfPagina.UBICACION_CREDITOS))
    paginas_cierre = list(curso.paginas_pdf.filter(ubicacion=CursoPdfPagina.UBICACION_CIERRE))
    for pagina in paginas_creditos + paginas_cierre:
        pagina.html_renderizado = render_markdown_seguro(pagina.texto_markdown_mostrado)

    # Los grados en sí NO se excluyen aunque queden sin ningún tema
    # accesible -- mismo comportamiento preexistente que un grado 100%
    # Práctica (ya quedaba con temas_activos vacío antes de este cambio, y
    # el template ya lo tolera: encabezado + entrada de índice sin ningún
    # Tema debajo). Cambiar eso sería una decisión nueva, no la filtrada
    # por acceso que se pidió acá.
    grados = list(curso.grados.filter(activo=True))
    for grado in grados:
        # Temas de Práctica excluidos -- ver docstring. Temas sin acceso
        # también -- ver el gate más arriba; ya vienen resueltos en
        # temas_lectura_accesibles_por_grado, no se vuelve a filtrar acá.
        temas_activos = temas_lectura_accesibles_por_grado[grado.id]
        for tema in temas_activos:
            bloques_pdf = []
            for bloque in tema.bloques.all():
                if bloque.tipo == BloqueContenido.TEXTO:
                    bloque.html_renderizado = render_markdown_seguro(bloque.texto_markdown_mostrado)
                    bloques_pdf.append(bloque)
                elif bloque.tipo == BloqueContenido.IMAGEN:
                    archivo = bloque.imagen_mostrada
                    if archivo:
                        # Ruta real en disco, no una URL -- el render corre en el
                        # mismo proceso con acceso directo al filesystem, no hace
                        # falta pasar por HTTP ni por bloque_imagen_archivo acá.
                        bloque.imagen_pdf_path = archivo.path
                        bloques_pdf.append(bloque)
                elif bloque.tipo == BloqueContenido.EJEMPLO_PARTITURA:
                    # Cada entrada ya es un data URI completo (data:image/png;base64,...)
                    # -- xhtml2pdf lo puede usar directo como src de <img>, confirmado
                    # antes de escribir esto. Si el frontend no mandó nada para este
                    # bloque (ej. JS desactivado, o el archivo no cargó), se lo salta
                    # -- mejor que mostrar un hueco roto en el PDF.
                    imagenes = imagenes_partitura.get(str(bloque.id))
                    if imagenes:
                        bloque.imagenes_partitura_pdf = imagenes
                        bloques_pdf.append(bloque)
                elif bloque.tipo == BloqueContenido.PARTITURA_DIVIDIDA:
                    izquierda = imagenes_partitura.get(f'{bloque.id}-izquierda')
                    derecha = imagenes_partitura.get(f'{bloque.id}-derecha')
                    if izquierda or derecha:
                        bloque.imagenes_partitura_izquierda_pdf = izquierda or []
                        bloque.imagenes_partitura_derecha_pdf = derecha or []
                        bloques_pdf.append(bloque)
            tema.bloques_pdf = bloques_pdf
        grado.temas_activos = temas_activos

    from .pdf_postproceso import corregir_maquetacion_pdf

    def _generar_pdf():
        html_string = render_to_string('trainer/curso_pdf.html', {
            'curso': curso, 'grados': grados,
            'portada_path': portada_path, 'contratapa_path': contratapa_path,
            'paginas_creditos': paginas_creditos, 'paginas_cierre': paginas_cierre,
        })
        html_string = corregir_maquetacion_pdf(html_string)
        buffer = io.BytesIO()
        pisa_status = pisa.CreatePDF(html_string, dest=buffer)
        return buffer, pisa_status

    # Primera pasada: todavía sin número de página en el índice (cada
    # grado.pagina_pdf/tema.pagina_pdf no existe todavía -- el template
    # los muestra vacíos, ver {{ grado.pagina_pdf|default:"" }}). Sirve
    # sólo para averiguar, leyendo el PDF resultante, en qué página cayó
    # cada entrada -- ver _resolver_paginas_indice.
    buffer, pisa_status = _generar_pdf()
    if pisa_status.err:
        return JsonResponse({'status': 'error', 'message': 'No se pudo generar el PDF.'}, status=500)

    paginas_indice = _resolver_paginas_indice(buffer.getvalue(), grados)
    for grado in grados:
        grado.pagina_pdf = paginas_indice.get(f'grado-{grado.id}')
        for tema in grado.temas_activos:
            tema.pagina_pdf = paginas_indice.get(f'tema-{tema.id}')

    # Segunda pasada: mismo contenido, ahora con los números ya
    # resueltos -- esta es la que se le manda al usuario. Dos pasadas
    # SIEMPRE, nunca un loop que pueda no converger (ver el comentario
    # grande en curso_pdf.html sobre por qué esto es deliberadamente
    # distinto de multiBuild/<pdf:toc>) -- el costo es duplicar el
    # tiempo de generación, aceptado explícitamente por el usuario.
    buffer, pisa_status = _generar_pdf()
    if pisa_status.err:
        return JsonResponse({'status': 'error', 'message': 'No se pudo generar el PDF.'}, status=500)

    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    nombre_archivo = "".join(c for c in curso.nombre_mostrado if c.isalnum() or c in " ._-").strip() or "curso"
    response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}.pdf"'
    return response


def _bloque_completado(bloque, user):
    """
    Única fuente de verdad de "¿el usuario ya superó este bloque-ejercicio?" --
    la usan tanto _bloque_desbloqueado() como tema_detail() (para el badge) y
    los endpoints de registrar/reiniciar. Devuelve True para cualquier tipo que
    no sea un ejercicio (nunca bloquea nada por sí solo).
    """
    from .models import BloqueContenido, PracticaDirigidaProgreso, RitmoMatematicaProgreso, CompletarCompasProgreso, LineasEspaciosProgreso, LigadurasPuntilloProgreso
    if bloque.tipo == BloqueContenido.PRACTICA_DIRIGIDA:
        progreso = PracticaDirigidaProgreso.objects.filter(user=user, bloque=bloque).first()
    elif bloque.tipo == BloqueContenido.RITMO_MATEMATICA:
        progreso = RitmoMatematicaProgreso.objects.filter(user=user, bloque=bloque).first()
    elif bloque.tipo == BloqueContenido.COMPLETAR_COMPAS:
        progreso = CompletarCompasProgreso.objects.filter(user=user, bloque=bloque).first()
    elif bloque.tipo == BloqueContenido.LINEAS_ESPACIOS:
        progreso = LineasEspaciosProgreso.objects.filter(user=user, bloque=bloque).first()
    elif bloque.tipo == BloqueContenido.LIGADURAS_PUNTILLO:
        progreso = LigadurasPuntilloProgreso.objects.filter(user=user, bloque=bloque).first()
    else:
        return True
    return bool(progreso and progreso.completado)


def _tipos_ejercicio():
    """Único lugar que enumera qué tipos de BloqueContenido participan del
    bloqueo secuencial -- agregar un ejercicio nuevo a la progresión (ver
    RITMO_MATEMATICA, COMPLETAR_COMPAS, LINEAS_ESPACIOS y LIGADURAS_PUNTILLO)
    es sumarlo acá, nada más."""
    from .models import BloqueContenido
    return (
        BloqueContenido.PRACTICA_DIRIGIDA, BloqueContenido.RITMO_MATEMATICA,
        BloqueContenido.COMPLETAR_COMPAS, BloqueContenido.LINEAS_ESPACIOS,
        BloqueContenido.LIGADURAS_PUNTILLO,
    )


def _bloque_desbloqueado(bloque, user):
    """
    Bloqueo persistente y server-side entre ejercicios de un mismo Tema (antes
    era puramente client-side y se reseteaba en cada recarga -- ver
    tema_detail.html). Desbloqueado si el bloque no es de tipo ejercicio, si es
    el primer bloque-ejercicio del Tema, o si el bloque-ejercicio INMEDIATO
    ANTERIOR (por orden, entre _tipos_ejercicio()) ya está completado para este
    usuario. Único punto de verdad -- lo usan tanto tema_detail() para decidir
    qué renderiza cada bloque como los endpoints que sirven/reciben datos de
    cada ejercicio, para que el bloqueo sea real y no solo cosmético.
    """
    tipos = _tipos_ejercicio()
    if bloque.tipo not in tipos:
        return True
    anterior = bloque.tema.bloques.filter(tipo__in=tipos, orden__lt=bloque.orden).order_by('-orden').first()
    return True if anterior is None else _bloque_completado(anterior, user)


def _metrica_compases_ligaduras(archivo_field):
    """
    Total esperado en sesentaycuatroavos por compás, según el <time> vigente
    en cada uno (music21 resuelve la herencia si un archivo MuseScore no
    redeclara <time> en todos los compases). Alimenta la validación
    client-side de puntillo en LIGADURAS_PUNTILLO: el alumno agrega puntillos
    a las notas dadas hasta que la suma de cada compás iguale este total.

    Sesentaycuatroavos, no dieciseisavos (a diferencia de Ritmo matemático/
    Completar el compás, que sí redondean a dieciseisavos) -- ahí el
    contenido es procedural, generado en JS, siempre múltiplo exacto de un
    dieciseisavo. Acá el archivo lo sube el admin y puede legítimamente tener
    fusas (32avos) u otra subdivisión más fina; redondear a dieciseisavos
    perdía precisión y acumulaba un error real (confirmado con un compás real
    con varias fusas, que mostraba más tiempo total del que efectivamente
    había). 64avos alcanza para cualquier subdivisión binaria común (hasta
    fusa) sin perder precisión -- tresillos y subdivisiones no binarias
    todavía pueden arrastrar un error mínimo de redondeo, aceptado por ahora.

    Self-contained a propósito -- no reutiliza los helpers privados del
    Analizador de orquestación (_tiempo_por_compas y compañía), que resuelven
    un problema más amplio (corregir métrica declarada contra duración real)
    para ESA feature; acá alcanza con leer el <time> tal cual lo declara el
    archivo, que el admin sube a mano y controla.
    """
    score = music21.converter.parse(archivo_field.path)
    compases = score.parts[0].getElementsByClass(music21.stream.Measure)
    return [round(c.barDuration.quarterLength * 16) for c in compases]


@login_required
@xframe_options_sameorigin
def tema_detail(request, curso_id, grado_numero, tema_slug):
    # SAMEORIGIN (no el DENY por defecto del sitio) porque curso_exportar_pdf
    # (ver curso_detail.html) carga esta misma página en un <iframe> oculto,
    # mismo origen, para pre-renderizar cada partitura a PNG antes de armar
    # el PDF del curso -- sin esto el navegador bloquea el iframe en
    # silencio (ni error ni evento distinto), __cursosTieneBloquesPartitura
    # queda undefined del lado del padre, y el capturador lo interpreta como
    # "este Tema no tiene partituras" -- el bug real que motivó este fix.
    from .models import Curso, Grado, Tema, PracticaDirigidaProgreso, RitmoMatematicaProgreso, CompletarCompasProgreso, LineasEspaciosProgreso, LigadurasPuntilloProgreso
    from .services import render_markdown_seguro
    from pagos.access import tema_es_accesible

    curso = get_object_or_404(Curso, id=curso_id, activo=True)
    grado = get_object_or_404(Grado, curso=curso, numero=grado_numero, activo=True)
    tema = get_object_or_404(Tema, grado=grado, slug=tema_slug, activo=True)

    # Gate real de acceso -- curso_detail/cursos_list solo pintan un candado
    # (vitrina), ESTA es la vista que de verdad lo hace cumplir. 403 directo
    # (no redirect) con la misma plantilla que pagos usa para "no disponible":
    # evita un viaje de ida y vuelta extra y ya trae el link de compra de
    # este curso puntual.
    if not tema_es_accesible(request.user, tema):
        return render(request, 'pagos/acceso_requerido.html', {'curso': curso, 'tema': tema}, status=403)

    # Navegación anterior/siguiente a través de TODO el curso (no solo dentro
    # del grado actual) -- orden estable: grado.numero primero, orden dentro
    # del grado después. select_related('grado') porque el link de cada uno
    # necesita el numero del grado al que pertenece, no necesariamente el
    # grado actual.
    temas_curso = list(
        Tema.objects.filter(grado__curso=curso, activo=True, grado__activo=True)
        .select_related('grado')
        .order_by('grado__numero', 'orden')
    )
    indice_actual = next(i for i, t in enumerate(temas_curso) if t.id == tema.id)
    tema_anterior = temas_curso[indice_actual - 1] if indice_actual > 0 else None
    tema_siguiente = temas_curso[indice_actual + 1] if indice_actual < len(temas_curso) - 1 else None

    bloques = list(tema.bloques.all())  # ya vienen en orden por Meta.ordering
    for bloque in bloques:
        if bloque.tipo == bloque.TEXTO:
            bloque.html_renderizado = render_markdown_seguro(bloque.texto_markdown_mostrado)
        elif bloque.tipo == bloque.EJEMPLO_PARTITURA:
            # es_mxl calculado server-side (mismo patrón que biblioteca_archivo/
            # orquestacion_ejercicio_archivo) -- nada de adivinar la extensión en JS.
            archivo_name = bloque.sheet_music.xml_file.name if bloque.sheet_music else bloque.fragmento_orquestacion.archivo.name
            bloque.es_mxl = pathlib.Path(archivo_name).suffix.lower() == '.mxl'
        elif bloque.tipo == bloque.PARTITURA_DIVIDIDA:
            # Mismo cálculo que EJEMPLO_PARTITURA, una vez por panel.
            archivo_izquierda = bloque.sheet_music_izquierda.xml_file.name if bloque.sheet_music_izquierda else bloque.fragmento_orquestacion_izquierda.archivo.name
            bloque.es_mxl_izquierda = pathlib.Path(archivo_izquierda).suffix.lower() == '.mxl'
            archivo_derecha = bloque.sheet_music_derecha.xml_file.name if bloque.sheet_music_derecha else bloque.fragmento_orquestacion_derecha.archivo.name
            bloque.es_mxl_derecha = pathlib.Path(archivo_derecha).suffix.lower() == '.mxl'
        elif bloque.tipo == bloque.PRACTICA_DIRIGIDA:
            bloque.bloqueado = not _bloque_desbloqueado(bloque, request.user)
            if not bloque.bloqueado:
                bloque.es_mxl_practica = pathlib.Path(bloque.musicxml_practica.name).suffix.lower() == '.mxl'
            bloque.progreso_usuario = PracticaDirigidaProgreso.objects.filter(user=request.user, bloque=bloque).first()
        elif bloque.tipo == bloque.RITMO_MATEMATICA:
            bloque.bloqueado = not _bloque_desbloqueado(bloque, request.user)
            bloque.progreso_usuario = RitmoMatematicaProgreso.objects.filter(user=request.user, bloque=bloque).first()
        elif bloque.tipo == bloque.COMPLETAR_COMPAS:
            bloque.bloqueado = not _bloque_desbloqueado(bloque, request.user)
            bloque.progreso_usuario = CompletarCompasProgreso.objects.filter(user=request.user, bloque=bloque).first()
        elif bloque.tipo == bloque.LINEAS_ESPACIOS:
            bloque.bloqueado = not _bloque_desbloqueado(bloque, request.user)
            bloque.progreso_usuario = LineasEspaciosProgreso.objects.filter(user=request.user, bloque=bloque).first()
        elif bloque.tipo == bloque.LIGADURAS_PUNTILLO:
            bloque.bloqueado = not _bloque_desbloqueado(bloque, request.user)
            if not bloque.bloqueado:
                bloque.es_mxl_ligaduras = pathlib.Path(bloque.musicxml_ligaduras.name).suffix.lower() == '.mxl'
                bloque.metrica_compases_json = json.dumps(_metrica_compases_ligaduras(bloque.musicxml_ligaduras))
            bloque.progreso_usuario = LigadurasPuntilloProgreso.objects.filter(user=request.user, bloque=bloque).first()

    response = render(request, 'trainer/tema_detail.html', {
        'curso': curso, 'grado': grado, 'tema': tema, 'bloques': bloques,
        'tema_anterior': tema_anterior, 'tema_siguiente': tema_siguiente,
    })
    # Django manda Referrer-Policy: same-origin por default (SecurityMiddleware,
    # ver SECURE_REFERRER_POLICY) -- eso hace que el navegador NO envíe referer
    # al cargar el iframe de YouTube/Vimeo de un bloque VIDEO, y YouTube devuelve
    # error 153 ("Error de configuración del reproductor") en videos con
    # reproducción restringida por dominio, que necesitan ver ese header para
    # verificar el origen. Confirmado en la práctica (no solo en la doc de
    # Google) con un video real. Scopeado a esta vista únicamente -- el resto
    # del sitio mantiene el default más estricto de Django; setdefault() en
    # SecurityMiddleware respeta un header ya seteado en la response.
    response['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response


@login_required
def bloque_imagen_archivo(request, bloque_id):
    """
    Sirve el archivo de un bloque IMAGEN -- mismo motivo que biblioteca_archivo/
    orquestacion_ejercicio_archivo: no resolver vía MEDIA_URL directo, que en
    PythonAnywhere se sirve por fuera de Django sin pasar por @login_required.
    imagen_mostrada resuelve español/inglés según el idioma activo -- que acá
    coincide con el idioma real de la request porque esta URL está dentro de
    i18n_patterns (el <img src> se generó con {% url %} bajo el prefijo /en/
    cuando corresponde, y LocaleMiddleware activa ese idioma para esta misma
    request antes de que se ejecute la vista).
    """
    from .models import BloqueContenido
    from pagos.access import tema_es_accesible
    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.IMAGEN)
    if not tema_es_accesible(request.user, bloque.tema):
        return HttpResponseForbidden("No tenés acceso a este contenido.")
    archivo = bloque.imagen_mostrada

    extension = pathlib.Path(archivo.name).suffix.lower()
    content_type = {
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.svg': 'image/svg+xml',
    }.get(extension, 'application/octet-stream')

    return FileResponse(
        archivo.open('rb'),
        content_type=content_type,
        filename=archivo.name,
    )


@login_required
def bloque_video_archivo(request, bloque_id):
    """
    Sirve el archivo de un bloque VIDEO con fuente Archivo subido -- mismo
    motivo que bloque_imagen_archivo (no exponer vía MEDIA_URL directo).
    FileResponse soporta el header Range de forma nativa (Django >= 3.0), así
    que arrastrar la barra de progreso del video no requiere nada especial acá.
    video_archivo_mostrado resuelve español/inglés según el idioma activo --
    mismo comentario que en bloque_imagen_archivo sobre por qué coincide con
    el idioma real de la request acá.
    """
    from .models import BloqueContenido
    from pagos.access import tema_es_accesible
    bloque = get_object_or_404(
        BloqueContenido, id=bloque_id, tipo=BloqueContenido.VIDEO, video_fuente=BloqueContenido.FUENTE_VIDEO_ARCHIVO,
    )
    if not tema_es_accesible(request.user, bloque.tema):
        return HttpResponseForbidden("No tenés acceso a este contenido.")
    archivo = bloque.video_archivo_mostrado

    extension = pathlib.Path(archivo.name).suffix.lower()
    content_type = {
        '.mp4': 'video/mp4',
        '.webm': 'video/webm',
        '.ogv': 'video/ogg',
        '.ogg': 'video/ogg',
        '.mov': 'video/quicktime',
    }.get(extension, 'application/octet-stream')

    return FileResponse(
        archivo.open('rb'),
        content_type=content_type,
        filename=archivo.name,
    )


@login_required
def bloque_practica_dirigida_archivo(request, bloque_id):
    """
    Sirve el musicxml_practica de un bloque PRACTICA_DIRIGIDA -- mismo motivo
    que bloque_imagen_archivo/bloque_video_archivo (no exponer vía MEDIA_URL
    directo). Sin distinción de idioma (a diferencia de imagen/video): el
    MusicXML del ejercicio es el mismo para cualquier idioma, ver el
    comentario en el modelo.
    """
    from .models import BloqueContenido
    from pagos.access import tema_es_accesible
    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.PRACTICA_DIRIGIDA)
    if not tema_es_accesible(request.user, bloque.tema):
        return HttpResponseForbidden("No tenés acceso a este contenido.")
    if not _bloque_desbloqueado(bloque, request.user):
        return HttpResponseForbidden("Este ejercicio todavía está bloqueado.")

    extension = pathlib.Path(bloque.musicxml_practica.name).suffix.lower()
    content_type = 'application/vnd.recordare.musicxml' if extension == '.mxl' else 'application/vnd.recordare.musicxml+xml'

    return FileResponse(
        bloque.musicxml_practica.open('rb'),
        content_type=content_type,
        filename=bloque.musicxml_practica.name,
    )


@login_required
def practica_dirigida_registrar(request, bloque_id):
    """
    Registra el resultado AGREGADO de un intento completo de un ejercicio de
    Práctica dirigida -- no hay tabla de intentos individuales por nota (ver
    PracticaDirigidaProgreso), solo el mejor resultado y un contador. POST-only,
    @login_required + CSRF normal (no @csrf_exempt -- a diferencia de
    log_study_session/api_update_project_state, esto no se dispara desde
    sendBeacon en un unload, es un fetch normal desde la propia página).
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import BloqueContenido, PracticaDirigidaProgreso
    from pagos.access import tema_es_accesible

    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.PRACTICA_DIRIGIDA)
    if not tema_es_accesible(request.user, bloque.tema):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a este contenido.'}, status=403)
    if not _bloque_desbloqueado(bloque, request.user):
        return JsonResponse({'status': 'error', 'message': 'Este ejercicio todavía está bloqueado.'}, status=403)

    try:
        data = json.loads(request.body)
        correctas = int(data.get('correctas', 0))
        total = int(data.get('total', 0))
        precision = round(100 * correctas / total) if total > 0 else 0

        progreso, _ = PracticaDirigidaProgreso.objects.get_or_create(user=request.user, bloque=bloque)
        progreso.notas_totales = total
        progreso.mejor_precision = max(progreso.mejor_precision, precision)
        progreso.veces_practicado += 1
        progreso.completado = progreso.mejor_precision >= bloque.precision_minima
        progreso.save()

        return JsonResponse({
            'status': 'success',
            'mejor_precision': progreso.mejor_precision,
            'completado': progreso.completado,
            'veces_practicado': progreso.veces_practicado,
        })
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=400)


@login_required
def bloque_ligaduras_puntillo_archivo(request, bloque_id):
    """
    Sirve el musicxml_ligaduras de un bloque LIGADURAS_PUNTILLO -- mismo
    patrón que bloque_practica_dirigida_archivo (no exponer vía MEDIA_URL
    directo, sin distinción de idioma).
    """
    from .models import BloqueContenido
    from pagos.access import tema_es_accesible
    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.LIGADURAS_PUNTILLO)
    if not tema_es_accesible(request.user, bloque.tema):
        return HttpResponseForbidden("No tenés acceso a este contenido.")
    if not _bloque_desbloqueado(bloque, request.user):
        return HttpResponseForbidden("Este ejercicio todavía está bloqueado.")

    extension = pathlib.Path(bloque.musicxml_ligaduras.name).suffix.lower()
    content_type = 'application/vnd.recordare.musicxml' if extension == '.mxl' else 'application/vnd.recordare.musicxml+xml'

    return FileResponse(
        bloque.musicxml_ligaduras.open('rb'),
        content_type=content_type,
        filename=bloque.musicxml_ligaduras.name,
    )


@login_required
def bloque_ligaduras_puntillo_registrar(request, bloque_id):
    """
    Registra el resultado AGREGADO de un intento de Ligaduras y Puntillo --
    mismo contrato exacto que practica_dirigida_registrar ({correctas, total}
    -> precisión), porque el criterio de completado es el mismo (umbral de
    precisión, no racha). `total` acá cuenta tanto los clicks de ligadura
    (correctos + incorrectos) como los intentos de puntillo (correcto = había
    un silencio inmediato para consumir; error = no lo había) -- deshacer un
    puntillo ya aplicado NO cuenta como un intento nuevo, ver el comentario en
    la IIFE de tema_detail.html.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import BloqueContenido, LigadurasPuntilloProgreso
    from pagos.access import tema_es_accesible

    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.LIGADURAS_PUNTILLO)
    if not tema_es_accesible(request.user, bloque.tema):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a este contenido.'}, status=403)
    if not _bloque_desbloqueado(bloque, request.user):
        return JsonResponse({'status': 'error', 'message': 'Este ejercicio todavía está bloqueado.'}, status=403)

    try:
        data = json.loads(request.body)
        correctas = int(data.get('correctas', 0))
        total = int(data.get('total', 0))
        precision = round(100 * correctas / total) if total > 0 else 0

        progreso, _ = LigadurasPuntilloProgreso.objects.get_or_create(user=request.user, bloque=bloque)
        progreso.acciones_totales = total
        progreso.mejor_precision = max(progreso.mejor_precision, precision)
        progreso.veces_practicado += 1
        progreso.completado = progreso.mejor_precision >= bloque.ligaduras_precision_minima
        progreso.save()

        return JsonResponse({
            'status': 'success',
            'mejor_precision': progreso.mejor_precision,
            'completado': progreso.completado,
            'veces_practicado': progreso.veces_practicado,
        })
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=400)


@login_required
def bloque_ritmo_matematica_registrar(request, bloque_id):
    """
    Registra la finalización de una tanda de Ritmo matemático -- mismo
    espíritu que practica_dirigida_registrar, pero sin porcentaje de precisión:
    acá no hay noción de "parcialmente correcto" por problema (el alumno sigue
    ajustando la zona de destino hasta sumar exacto, o abandona el problema),
    así que llegar a este endpoint ya implica que resolvió los
    bloque.ritmo_problemas_requeridos problemas de la tanda -- mismo nivel de
    confianza en el cliente que ya acepta practica_dirigida_registrar con
    correctas/total autoreportados.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import BloqueContenido, RitmoMatematicaProgreso
    from pagos.access import tema_es_accesible

    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.RITMO_MATEMATICA)
    if not tema_es_accesible(request.user, bloque.tema):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a este contenido.'}, status=403)
    if not _bloque_desbloqueado(bloque, request.user):
        return JsonResponse({'status': 'error', 'message': 'Este ejercicio todavía está bloqueado.'}, status=403)

    progreso, _ = RitmoMatematicaProgreso.objects.get_or_create(user=request.user, bloque=bloque)
    progreso.veces_practicado += 1
    progreso.mejor_racha = max(progreso.mejor_racha, bloque.ritmo_problemas_requeridos)
    progreso.completado = True
    progreso.save()

    return JsonResponse({
        'status': 'success',
        'mejor_racha': progreso.mejor_racha,
        'completado': progreso.completado,
        'veces_practicado': progreso.veces_practicado,
    })


@login_required
def bloque_completar_compas_registrar(request, bloque_id):
    """
    Registra la finalización de una tanda de Completar el compás -- mismo
    espíritu/confianza que bloque_ritmo_matematica_registrar: cada compás es
    de elección única (una figura/silencio o no), no hay porcentaje parcial
    que registrar por intento, así que llegar acá ya implica que resolvió los
    bloque.compas_problemas_requeridos compases de la tanda.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import BloqueContenido, CompletarCompasProgreso
    from pagos.access import tema_es_accesible

    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.COMPLETAR_COMPAS)
    if not tema_es_accesible(request.user, bloque.tema):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a este contenido.'}, status=403)
    if not _bloque_desbloqueado(bloque, request.user):
        return JsonResponse({'status': 'error', 'message': 'Este ejercicio todavía está bloqueado.'}, status=403)

    progreso, _ = CompletarCompasProgreso.objects.get_or_create(user=request.user, bloque=bloque)
    progreso.veces_practicado += 1
    progreso.mejor_racha = max(progreso.mejor_racha, bloque.compas_problemas_requeridos)
    progreso.completado = True
    progreso.save()

    return JsonResponse({
        'status': 'success',
        'mejor_racha': progreso.mejor_racha,
        'completado': progreso.completado,
        'veces_practicado': progreso.veces_practicado,
    })


@login_required
def bloque_lineas_espacios_registrar(request, bloque_id):
    """
    Registra la finalización de una tanda de Ubicación de líneas y espacios --
    mismo espíritu/confianza que bloque_completar_compas_registrar: cada caso
    es de elección única, así que llegar acá ya implica que resolvió los
    bloque.lineas_problemas_requeridos casos de la tanda.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import BloqueContenido, LineasEspaciosProgreso
    from pagos.access import tema_es_accesible

    bloque = get_object_or_404(BloqueContenido, id=bloque_id, tipo=BloqueContenido.LINEAS_ESPACIOS)
    if not tema_es_accesible(request.user, bloque.tema):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a este contenido.'}, status=403)
    if not _bloque_desbloqueado(bloque, request.user):
        return JsonResponse({'status': 'error', 'message': 'Este ejercicio todavía está bloqueado.'}, status=403)

    progreso, _ = LineasEspaciosProgreso.objects.get_or_create(user=request.user, bloque=bloque)
    progreso.veces_practicado += 1
    progreso.mejor_racha = max(progreso.mejor_racha, bloque.lineas_problemas_requeridos)
    progreso.completado = True
    progreso.save()

    return JsonResponse({
        'status': 'success',
        'mejor_racha': progreso.mejor_racha,
        'completado': progreso.completado,
        'veces_practicado': progreso.veces_practicado,
    })


@login_required
def bloque_progreso_reiniciar(request, bloque_id):
    """
    Reinicia el progreso propio de un bloque-ejercicio para "empezar de cero"
    -- pedido explícito del usuario junto con el bloqueo persistente: si se
    completó por error o se quiere repasar desde cero, hay que poder volver a
    bloquear lo que dependía de él, no solo volver a intentarlo. Genérico por
    tipo (ver _tipos_ejercicio()), no un endpoint separado por cada uno.

    Reinicia en CASCADA -- también borra el progreso de todos los
    bloques-ejercicio POSTERIORES (por orden) dentro del mismo Tema, no solo
    el bloque puntual. Sin esto, reiniciar el Ejercicio 1 solo re-bloqueaba el
    2 pero el 3 seguía marcado completado con su propio progreso intacto (su
    candado depende de si el 2 está completado, no directamente del 1) --
    quedaba accesible/completo un ejercicio "posterior a uno que ahora hay que
    rehacer desde cero", que no es lo que "empezar de cero" pide.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import BloqueContenido, PracticaDirigidaProgreso, RitmoMatematicaProgreso, CompletarCompasProgreso, LineasEspaciosProgreso, LigadurasPuntilloProgreso
    from pagos.access import tema_es_accesible

    bloque = get_object_or_404(BloqueContenido, id=bloque_id)
    if not tema_es_accesible(request.user, bloque.tema):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a este contenido.'}, status=403)
    tipos = _tipos_ejercicio()
    if bloque.tipo not in tipos:
        return JsonResponse({'status': 'error', 'message': 'Este bloque no tiene progreso para reiniciar.'}, status=400)

    posteriores = bloque.tema.bloques.filter(tipo__in=tipos, orden__gte=bloque.orden)
    for b in posteriores:
        if b.tipo == BloqueContenido.PRACTICA_DIRIGIDA:
            PracticaDirigidaProgreso.objects.filter(user=request.user, bloque=b).delete()
        elif b.tipo == BloqueContenido.RITMO_MATEMATICA:
            RitmoMatematicaProgreso.objects.filter(user=request.user, bloque=b).delete()
        elif b.tipo == BloqueContenido.COMPLETAR_COMPAS:
            CompletarCompasProgreso.objects.filter(user=request.user, bloque=b).delete()
        elif b.tipo == BloqueContenido.LINEAS_ESPACIOS:
            LineasEspaciosProgreso.objects.filter(user=request.user, bloque=b).delete()
        elif b.tipo == BloqueContenido.LIGADURAS_PUNTILLO:
            LigadurasPuntilloProgreso.objects.filter(user=request.user, bloque=b).delete()

    return JsonResponse({'status': 'success'})


@login_required
def orquestacion_ejercicio_datos(request, fragmento_id):
    from .models import FragmentoOrquestacion
    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)

    try:
        score = music21.converter.parse(fragmento.archivo.path)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo leer el archivo: {e}'}, status=500)

    tempos = score.recurse().getElementsByClass(music21.tempo.MetronomeMark)
    tempo_bpm = (tempos[0].number if tempos else None) or 100
    # Números REALES de compás (ver _numeros_compas_de_partes) -- hace falta para
    # dimensionar el ancho del pentagrama en el ejercicio libre (ver
    # orquestacion_libre_ejercicio.html) Y para que el frontend pueda tagear cada celda
    # de su grilla compás×instrumento con el mismo número real que trae cada nota (ver
    # 'compas' en _notas_piano_para_ejercicio) -- nunca se puede asumir que los compases
    # arrancan en 1 ni que son contiguos (una pieza con anacrusa suele numerar su primer
    # compás como 0 en music21; confirmado como causa real de un bug reportado: la
    # validación de compás del ejercicio libre nunca coincidía, y los pentagramas en
    # blanco salían en 4/4 en vez del compás real de la pieza).
    numeros_compas = _numeros_compas_de_partes(score.parts)

    return JsonResponse({
        'status': 'success',
        'fragmento': {'nombre': fragmento.nombre, 'tempo_bpm': tempo_bpm, 'numeros_compas': numeros_compas},
        'notas': _notas_piano_para_ejercicio(score),
    })


ORDEN_PARTES_ORQUESTACION = ['Violín I', 'Violín II', 'Viola', 'Violonchelo', 'Contrabajo']

CLEFES_EJERCICIO_ORQUESTACION = {
    'Violín I': music21.clef.TrebleClef,
    'Violín II': music21.clef.TrebleClef,
    'Viola': music21.clef.AltoClef,
    'Violonchelo': music21.clef.BassClef,
    'Contrabajo': music21.clef.BassClef,
}

INSTRUMENTOS_EJERCICIO_ORQUESTACION = {
    'Violín I': music21.instrument.Violin,
    'Violín II': music21.instrument.Violin,
    'Viola': music21.instrument.Viola,
    'Violonchelo': music21.instrument.Violoncello,
    'Contrabajo': music21.instrument.Contrabass,
}

OCTAVAS_VALIDAS_EJERCICIO = (-1, 0, 1)

# Mapeo clave_rango (una clave de models.RANGOS_COMODOS) -> clase music21.instrument.*,
# clase de clave (clef) por defecto y familia orquestal, para el ejercicio de
# orquestación LIBRE (drag, instrumentos abiertos vía InstrumentoHabilitadoOrquestacion)
# -- generaliza INSTRUMENTOS_EJERCICIO_ORQUESTACION/CLEFES_EJERCICIO_ORQUESTACION (que
# siguen existiendo tal cual arriba, sin tocar, solo para las 5 partes fijas del
# ejercicio de pintado) a los 18 instrumentos de RANGOS_COMODOS. Cubre TODAS sus claves
# -- si el admin habilita cualquier clave_rango, esto tiene que resolver.
# 'familia' usa exactamente la misma clasificación madera/metal/cuerda que
# AudioEngine.FAMILIAS_INSTRUMENTO (static/js/audio_engine.js) -- una sola taxonomía,
# reusada tanto para elegir el timbre genérico de reproducción como para agrupar los
# botones de sección (Cuerdas/Vientos/Bronces) del ejercicio libre. No hay ningún
# instrumento de percusión en RANGOS_COMODOS todavía, así que esa sección queda fuera
# de este mapeo por ahora.
INSTRUMENTOS_ORQUESTACION_INFO = {
    'Flautín': {'clase': music21.instrument.Piccolo, 'clave': music21.clef.TrebleClef, 'familia': 'madera'},
    'Flauta': {'clase': music21.instrument.Flute, 'clave': music21.clef.TrebleClef, 'familia': 'madera'},
    'Corno Inglés': {'clase': music21.instrument.EnglishHorn, 'clave': music21.clef.TrebleClef, 'familia': 'madera'},
    'Oboe': {'clase': music21.instrument.Oboe, 'clave': music21.clef.TrebleClef, 'familia': 'madera'},
    'Clarinete Bajo': {'clase': music21.instrument.BassClarinet, 'clave': music21.clef.TrebleClef, 'familia': 'madera'},
    'Clarinete': {'clase': music21.instrument.Clarinet, 'clave': music21.clef.TrebleClef, 'familia': 'madera'},
    'Contrafagot': {'clase': music21.instrument.Contrabassoon, 'clave': music21.clef.BassClef, 'familia': 'madera'},
    'Fagot': {'clase': music21.instrument.Bassoon, 'clave': music21.clef.BassClef, 'familia': 'madera'},
    'Corno': {'clase': music21.instrument.Horn, 'clave': music21.clef.TrebleClef, 'familia': 'metal'},
    'Trompeta': {'clase': music21.instrument.Trumpet, 'clave': music21.clef.TrebleClef, 'familia': 'metal'},
    'Trombón Bajo': {'clase': music21.instrument.BassTrombone, 'clave': music21.clef.BassClef, 'familia': 'metal'},
    'Trombón': {'clase': music21.instrument.Trombone, 'clave': music21.clef.BassClef, 'familia': 'metal'},
    'Tuba': {'clase': music21.instrument.Tuba, 'clave': music21.clef.BassClef, 'familia': 'metal'},
    'Violín': {'clase': music21.instrument.Violin, 'clave': music21.clef.TrebleClef, 'familia': 'cuerda'},
    'Viola': {'clase': music21.instrument.Viola, 'clave': music21.clef.AltoClef, 'familia': 'cuerda'},
    'Violonchelo': {'clase': music21.instrument.Violoncello, 'clave': music21.clef.BassClef, 'familia': 'cuerda'},
    'Contrabajo': {'clase': music21.instrument.Contrabass, 'clave': music21.clef.BassClef, 'familia': 'cuerda'},
    'Arpa': {'clase': music21.instrument.Harp, 'clave': music21.clef.TrebleClef, 'familia': 'cuerda'},
}

def _ajuste_escrito_semitonos(clave_rango):
    """
    Semitonos a sumar a la altura SONANDO (nb.ps + 12*octava_relativa, ver
    _serializar_instrumentos_habilitados) para obtener la altura ESCRITA
    equivalente -- necesario para el chequeo de rango en tiempo real del
    frontend del ejercicio libre, que compara contra RANGOS_COMODOS (en pitch
    ESCRITO, ver su docstring en models.py).

    music21 define Instrument.transposition como el intervalo de ESCRITO a
    SONANDO (ej. Clarinet = M-2: escrito Do suena Sib, un tono abajo) --
    confirmado empíricamente antes de escribir esto (no asumido) recorriendo
    los 18 instrumentos de RANGOS_COMODOS uno por uno. El ajuste es el signo
    opuesto: escrito = sonando - transposicion.semitones.

    Sin este ajuste, el chequeo de rango del ejercicio de pintado (que no lo
    aplica) queda mal para Contrabajo -- confirmado con el mismo cálculo: un
    Do4 asignado a Contrabajo con octava 0 pasa el chequeo de rango (compara
    contra el techo escrito G4 sin corregir), pero el Score final generado
    (toWrittenPitch(), transposition=P-8) sale escrito una octava arriba, por
    encima de ese mismo techo. No se toca el ejercicio de pintado ya en uso
    (fuera de alcance de este trabajo), pero el ejercicio libre nuevo sí
    aplica el ajuste correcto desde el arranque.
    """
    info = INSTRUMENTOS_ORQUESTACION_INFO[clave_rango]
    transposicion = info['clase']().transposition
    return -transposicion.semitones if transposicion is not None else 0


INTERVALO_POR_OCTAVA_EJERCICIO = {
    -1: music21.interval.Interval('P-8'),
    0: None,
    1: music21.interval.Interval('P8'),
}


def _transportar_pitch_preservando_grafia(nombre_pitch, octava):
    """
    Construye el Pitch SIEMPRE a partir del nombre original (nameWithOctave de
    music21, ej. "D#4"), nunca desde .ps — construir con Pitch(ps=...) le deja a
    music21 elegir la grafía por convención propia (ps=75 sale "E-5", no "D#5"),
    ensuciando la ortografía del original y generando becuadros espurios en notas
    vecinas (verificado). Transponer por un intervalo de OCTAVA JUSTA (P8/P-8, no
    aritmética de semitonos) preserva el nombre de nota y la alteración por
    definición — P8 de D#4 es D#5, nunca Eb5.
    """
    p = music21.pitch.Pitch(nombre_pitch)
    intervalo = INTERVALO_POR_OCTAVA_EJERCICIO.get(octava)
    if intervalo is not None:
        p = p.transpose(intervalo)
    return p


def _numeros_compas_de_partes(partes_originales):
    """
    Lista ORDENADA de los números de compás REALES presentes en las partes originales
    -- nunca se asume que arrancan en 1 ni que son contiguos. Una pieza con compás de
    anacrusa, por ejemplo, suele numerar su primer compás como 0 en music21 (confirmado
    con un caso real: una pieza en 3/4 con anacrusa generaba pentagramas en blanco en
    4/4 y validaciones de compás que nunca coincidían, porque el resto del pipeline
    asumía "range(1, compases_totales+1)" en vez de leer los números reales). Se calcula
    sobre la UNIÓN de todas las partes (no alcanza con la primera -- un piano a dos
    manos parseado como dos PartStaff podría, en teoría, traer compases declarados de
    forma ligeramente distinta entre mano y mano).
    """
    numeros = set()
    for p in partes_originales:
        for m in p.getElementsByClass(music21.stream.Measure):
            numeros.add(m.number)
    return sorted(numeros)


def _tiempo_y_armadura_por_compas(partes_originales, numeros_compas):
    """
    Recorre todas las partes originales (no solo la primera) buscando dónde se declaran
    explícitamente compás/armadura, y rellena hacia adelante para los compases donde no
    se vuelven a declarar — soporta cambios de compás a mitad de la obra en vez de asumir
    un único compás constante. `numeros_compas` son los números REALES de compás (ver
    _numeros_compas_de_partes) -- ver ahí por qué no se puede asumir que arrancan en 1.
    """
    tiempo_explicito = {}
    armadura = None
    for p in partes_originales:
        for m in p.getElementsByClass(music21.stream.Measure):
            if m.number not in tiempo_explicito:
                # .recurse() en vez de un getElementsByClass plano -- algunos exportadores
                # dejan el <time>/<key> anidado dentro de una Voice en vez de como hijo
                # directo del Measure (ej. compases con más de una voz simultánea); un
                # scan plano se lo perdía en esos casos, quedando en el default 4/4 más
                # abajo aunque la pieza sí declarara su compás real.
                ts_list = m.recurse().getElementsByClass(music21.meter.TimeSignature)
                if ts_list:
                    tiempo_explicito[m.number] = ts_list[0]
            if armadura is None:
                ks_list = m.recurse().getElementsByClass(music21.key.KeySignature)
                if ks_list:
                    armadura = ks_list[0]

    resultado = {}
    actual = tiempo_explicito.get(numeros_compas[0]) or music21.meter.TimeSignature('4/4')
    for numero in numeros_compas:
        if numero in tiempo_explicito:
            actual = tiempo_explicito[numero]
        resultado[numero] = actual
    return resultado, armadura


def _offsets_inicio_compas(part):
    return {m.number: m.offset for m in part.getElementsByClass(music21.stream.Measure)}


def _duraciones_reales_por_compas(numeros_compas, offsets_inicio, tiempo_por_compas):
    """
    Duración REAL (en negras) de cada compás, derivada de la diferencia entre los
    offsets de inicio de compases consecutivos -- NUNCA se asume igual a la duración
    "de manual" del compás DECLARADO (tiempo_compas.barDuration.quarterLength).

    Confirmado con un caso real: un archivo exportado de MuseScore declaraba <time>
    4/4 en sus <attributes>, pero cada compás solo tenía 3 negras de contenido real
    (un `<backup>` de 6 divisiones con divisions=2, o sea 3 negras) -- music21 arranca
    igual el compás 2 en el offset 3.0, no en el 4.0 que correspondería a un 4/4
    genuino, y sigue reportando el <time> declarado (4/4) sin corregirlo. Usar
    barDuration ahí generaba silencios de 4 negras en un compás que en la pieza real
    dura 3, corriendo TODO lo que viene después y rompiendo la validación de compás
    del arrastre (una nota del "compás 2 real" nunca caía donde el pentagrama en
    blanco la esperaba). Esto es una inconsistencia del archivo fuente (compás
    declarado vs. contenido real no coinciden) que no se puede "corregir" adivinando
    cuál de los dos es el correcto -- se prioriza el offset real porque es el que
    también usa el resto del pipeline (_offsets_inicio_compas) para ubicar notas.

    El último compás no tiene un "siguiente" con el que restar -- ahí no queda otra
    que asumir la duración declarada (tiempo_por_compas), sin poder verificarla.
    """
    duraciones = {}
    for i, numero in enumerate(numeros_compas):
        if i + 1 < len(numeros_compas) and numero in offsets_inicio and numeros_compas[i + 1] in offsets_inicio:
            duraciones[numero] = offsets_inicio[numeros_compas[i + 1]] - offsets_inicio[numero]
        else:
            duraciones[numero] = tiempo_por_compas[numero].barDuration.quarterLength
    return duraciones


def _corregir_tiempo_por_duracion_real(numeros_compas, tiempo_por_compas, duraciones_por_compas):
    """
    Corrige tiempo_por_compas para que el compás INSERTADO en la parte generada
    coincida con la duración REAL de cada compás (duraciones_por_compas) en vez de la
    declarada en el archivo fuente, cuando ambas no coinciden.

    Necesario porque insertar igual el compás DECLARADO (aunque no coincida con el
    contenido real) no es inofensivo: confirmado reparseando un caso real (MuseScore
    declaraba <time> 4/4, cada compás real tenía 3 negras de contenido) que music21
    "completa" en silencio el compás con una negra invisible extra para llegar a lo
    que el 4/4 insertado promete -- y esa negra invisible SÍ corre el offset real de
    todo lo que viene después un compás entero atrás (confirmado: el compás 2 quedaba
    en el beat 4.0 en vez del 3.0 real), reproduciendo el mismo problema que se venía
    arrastrando, ahora escondido detrás de un silencio no impreso en vez de uno visible.

    Solo se corrige cuando la duración real es un número entero de negras (el caso
    confirmado) -- construir un compás con un denominador distinto de 4 (corcheas,
    dieciseisavos) sin poder verificarlo arriesga construir algo peor que lo
    declarado, así que ahí se prioriza lo declarado tal cual.
    """
    resultado = {}
    for numero in numeros_compas:
        duracion_real = duraciones_por_compas[numero]
        if duracion_real > 0 and duracion_real == int(duracion_real):
            resultado[numero] = music21.meter.TimeSignature(f'{int(duracion_real)}/4')
        else:
            resultado[numero] = tiempo_por_compas[numero]
    return resultado


def _armar_parte_orquestal(nombre, eventos_por_compas, numeros_compas, tiempo_por_compas, duraciones_por_compas, armadura):
    """Envoltorio sobre _armar_parte_orquestal_libre() para el ejercicio de pintado
    (5 partes fijas) -- no cambia su comportamiento, solo resuelve instrumento/clave
    desde los dicts fijos de siempre en vez de recibirlos como parámetro."""
    return _armar_parte_orquestal_libre(
        nombre, INSTRUMENTOS_EJERCICIO_ORQUESTACION[nombre], CLEFES_EJERCICIO_ORQUESTACION[nombre],
        eventos_por_compas, numeros_compas, tiempo_por_compas, duraciones_por_compas, armadura,
    )


def _armar_parte_orquestal_libre(nombre, clase_instrumento, clase_clave, eventos_por_compas, numeros_compas, tiempo_por_compas, duraciones_por_compas, armadura):
    """
    Generaliza _armar_parte_orquestal() a una lista ABIERTA de instrumentos (ejercicio
    de orquestación libre, vía InstrumentoHabilitadoOrquestacion) -- misma lógica exacta,
    solo que instrumento/clave se reciben como parámetro en vez de resolverse desde los
    dicts fijos de las 5 partes del ejercicio de pintado.

    eventos_por_compas: {numero_compas: [{'offset_local', 'duracion', 'pitch' (music21.pitch.Pitch, ya con la octava aplicada y grafía heredada), 'graces'}, ...]}.
    Los compases sin eventos quedan enteramente en silencio. Los silencios se calculan
    a mano (antes de la primera nota, entre notas, después de la última) — makeRests()
    de music21 no dio resultados confiables en las pruebas (compases con duración
    incorrecta o directamente vacíos sin silencio explícito). Varias notas del mismo
    instrumento en el mismo offset (ej. dobles cuerdas, o varias copias del alumno
    cayendo en el mismo instrumento y tiempo) se combinan en un acorde en vez de
    insertarse superpuestas — los acordes no llevan graces en v1 (simplificación
    deliberada: decorar un acorde completo es mucho menos común y complica bastante el
    agrupamiento). Para una nota individual, sus graces (si tiene) se insertan como
    Note(...).getGrace() en el mismo offset, justo antes de la nota principal.
    """
    parte = music21.stream.Part()
    instr = clase_instrumento()
    instr.partName = nombre
    parte.insert(0, instr)

    for indice, numero in enumerate(numeros_compas):
        compas = music21.stream.Measure(number=numero)
        tiempo_compas = tiempo_por_compas[numero]
        duracion_compas = duraciones_por_compas[numero]

        if indice == 0:
            # Sin esto music21 no emite NINGÚN <clef> en el XML exportado (verificado) —
            # queda a criterio del renderizador, que es peor que elegir mal.
            compas.insert(0, clase_clave())
            if armadura is not None:
                compas.insert(0, copy.deepcopy(armadura))
            compas.insert(0, copy.deepcopy(tiempo_compas))
        elif tiempo_compas.ratioString != tiempo_por_compas[numeros_compas[indice - 1]].ratioString:
            compas.insert(0, copy.deepcopy(tiempo_compas))

        agrupados = {}
        for ev in eventos_por_compas.get(numero, []):
            clave = round(ev['offset_local'], 6)
            agrupados.setdefault(clave, []).append(ev)

        cursor = 0.0
        for offset_local in sorted(agrupados.keys()):
            grupo = agrupados[offset_local]
            offset_ajustado = min(offset_local, duracion_compas)
            if offset_ajustado > cursor:
                compas.insert(cursor, music21.note.Rest(quarterLength=offset_ajustado - cursor))
            duracion = min(max(e['duracion'] for e in grupo), duracion_compas - offset_ajustado)
            if duracion <= 0:
                continue
            if len(grupo) == 1:
                graces_del_grupo = grupo[0].get('graces', [])
                notas_grace = []
                for grace_info in graces_del_grupo:
                    # type explícito preserva la figura notada del adorno original (ej.
                    # 'eighth') — sin esto, la nota base cae al default de music21
                    # ('quarter') antes de volverse grace, y sale como negra en vez de
                    # corchea en el XML (verificado, causa probable de que el mordente
                    # se dibujara incompleto/distinto en OSMD).
                    grace_note = music21.note.Note(grace_info['pitch'], type=grace_info['tipo']).getGrace()
                    # Plica siempre hacia arriba en las grace notes — sin esto, el
                    # cálculo automático de plica por altura (convención normal para
                    # notas regulares) puede darles plica abajo si están agudas,
                    # dejando el mordente "dado vuelta". Solo afecta a las graces, no a
                    # la nota principal ni al resto de la parte.
                    grace_note.stemDirection = 'up'
                    notas_grace.append(grace_note)
                # Beam explícito entre las graces consecutivas, como en el original (dos
                # corcheas beameadas) — experimento acotado para ver si ayuda al
                # renderizado; no cambia el dato musical si no ayuda.
                if len(notas_grace) >= 2:
                    notas_grace[0].beams.append('start')
                    for intermedia in notas_grace[1:-1]:
                        intermedia.beams.append('continue')
                    notas_grace[-1].beams.append('stop')
                for grace_note in notas_grace:
                    compas.insert(offset_ajustado, grace_note)
                elemento = music21.note.Note(grupo[0]['pitch'], quarterLength=duracion)
            else:
                elemento = music21.chord.Chord(
                    [e['pitch'] for e in grupo], quarterLength=duracion
                )
            compas.insert(offset_ajustado, elemento)
            cursor = offset_ajustado + duracion

        if cursor < duracion_compas:
            compas.insert(cursor, music21.note.Rest(quarterLength=duracion_compas - cursor))

        parte.append(compas)

    # El exportador de music21 beamea automáticamente las corcheas sueltas cuando NO
    # hay ningún beam explícito en la parte — pero en cuanto agregamos el beam manual
    # de las graces, ese beaming automático dejó de correr para el resto del compás
    # (verificado: las corcheas principales quedaban sueltas). makeBeams() recalcula el
    # agrupamiento de corcheas según el compás, como un copista, y no pisa el beam
    # manual que ya tienen las graces (verificado con reparseo: ambos sobreviven juntos).
    parte.makeBeams(inPlace=True)
    parte.makeTies(inPlace=True)
    return parte


def _generar_score_orquestal(score_original, notas_por_id, asignaciones):
    """
    Arma un Score de music21 de 5 partes (Violín I, Violín II, Viola, Violonchelo,
    Contrabajo) a partir de las asignaciones del ejercicio de pintado. `asignaciones`
    es {notaId: [{'instrumento','octava'}, ...]} — una nota puede aparecer en varias
    partes a la vez (multi-asignación, ej. duplicar en octavas entre Violín I y II).
    Cada nota conserva compás/offset/duración originales; el modificador de octava de
    cada asignación se aplica ANTES de armar la nota, transponiendo por octava justa
    (P8/P-8) el Pitch original — nunca reconstruyendo desde .ps, que le deja a music21
    elegir la grafía por convención propia y puede cambiar D#4 por Eb4 (verificado,
    ver _transportar_pitch_preservando_grafia). El contrabajo, además, es instrumento
    transpositor real (Contrabass.transposition = P-8 en music21) — se arma el score
    con las alturas que SUENAN y se marca atSoundingPitch=True + toWrittenPitch() para
    que la parte de contrabajo salga escrita una octava arriba de lo que suena, como
    corresponde, preservando igual la grafía original (verificado); las demás partes
    no tienen transposition y quedan intactas.
    """
    partes_originales = list(score_original.parts)
    numeros_compas = _numeros_compas_de_partes(partes_originales)
    tiempo_por_compas, armadura = _tiempo_y_armadura_por_compas(partes_originales, numeros_compas)
    offsets_inicio = _offsets_inicio_compas(partes_originales[0])
    duraciones_por_compas = _duraciones_reales_por_compas(numeros_compas, offsets_inicio, tiempo_por_compas)
    tiempo_por_compas = _corregir_tiempo_por_duracion_real(numeros_compas, tiempo_por_compas, duraciones_por_compas)

    eventos_por_instrumento = {nombre: {} for nombre in ORDEN_PARTES_ORQUESTACION}
    for nota_id, lista in asignaciones.items():
        evento = notas_por_id[nota_id]
        compas = evento['compas']
        offset_local = evento['offset'] - offsets_inicio.get(compas, 0.0)
        for asignacion in lista:
            instrumento = asignacion['instrumento']
            octava = asignacion['octava']
            graces_transportadas = [
                {'pitch': _transportar_pitch_preservando_grafia(g['pitch'], octava), 'tipo': g['tipo']}
                for g in evento.get('graces', [])
            ]
            eventos_por_instrumento[instrumento].setdefault(compas, []).append({
                'offset_local': offset_local,
                'duracion': evento['duracion_ql'],
                'pitch': _transportar_pitch_preservando_grafia(evento['pitch'], octava),
                'graces': graces_transportadas,
            })

    score = music21.stream.Score()
    for nombre in ORDEN_PARTES_ORQUESTACION:
        parte = _armar_parte_orquestal(
            nombre, eventos_por_instrumento[nombre], numeros_compas, tiempo_por_compas, duraciones_por_compas, armadura
        )
        score.insert(0, parte)

    score.atSoundingPitch = True
    score_escrito = score.toWrittenPitch()
    # Sin esto, GeneralObjectExporter completa un título ("Music21 Fragment") Y un
    # compositor ("Music21") default -- confirmado que un Metadata() vacío NO alcanza
    # para ninguno de los dos (el default sigue apareciendo), hace falta title='' y
    # composer='' explícitos en ambos. El compositor "Music21" fue el que seguía
    # apareciendo en pantalla después de sacar solo el título (bug real reportado).
    score_escrito.insert(0, music21.metadata.Metadata())
    score_escrito.metadata.title = ''
    score_escrito.metadata.composer = ''

    exporter = music21.musicxml.m21ToXml.GeneralObjectExporter(score_escrito)
    return exporter.parse().decode('utf-8')


def _generar_score_orquestal_libre(score_original, notas_por_id, asignaciones, instrumentos_a_renderizar):
    """
    Generaliza _generar_score_orquestal() al ejercicio de orquestación LIBRE: arma una
    parte por cada instrumento de `instrumentos_a_renderizar` INCONDICIONALMENTE (con
    compases enteros en silencio si todavía no tiene ninguna nota asignada) -- a
    diferencia de una versión anterior de esta función (que solo generaba partes para
    instrumentos que ya aparecían en `asignaciones`), acá hace falta el pentagrama en
    blanco completo desde el arranque: el ejercicio libre muestra los atriles de las
    secciones activas (Cuerdas/Vientos/Bronces) vacíos ANTES de que el alumno arrastre
    nada, no recién al generar una vista previa final.

    `asignaciones` es {notaId: [{'instrumento_id', 'octava'}, ...]} -- instrumento_id
    referencia la PK de InstrumentoHabilitadoOrquestacion, NUNCA su nombre/clave_rango
    directo (el cliente no manda eso, ver orquestacion_libre_ejercicio_generar). Puede
    ser un dict vacío (estado inicial, sin ninguna nota asignada todavía).
    `instrumentos_a_renderizar` es una lista de InstrumentoHabilitadoOrquestacion ya
    resuelta y validada por el llamador (los instrumentos de las secciones que el
    alumno tiene activas en ese momento) -- si una nota quedó asignada a un instrumento
    que no está en esta lista (ej. el alumno apagó esa sección después de asignarla),
    esa asignación simplemente no se renderiza, sin perderse (sigue en memoria del
    frontend, vuelve a aparecer si se reactiva la sección). Mismo criterio de
    octava/grafía/graces/sounding-pitch que _generar_score_orquestal -- ver ahí para
    el detalle, no se repite acá.
    """
    partes_originales = list(score_original.parts)
    numeros_compas = _numeros_compas_de_partes(partes_originales)
    tiempo_por_compas, armadura = _tiempo_y_armadura_por_compas(partes_originales, numeros_compas)
    offsets_inicio = _offsets_inicio_compas(partes_originales[0])
    duraciones_por_compas = _duraciones_reales_por_compas(numeros_compas, offsets_inicio, tiempo_por_compas)
    tiempo_por_compas = _corregir_tiempo_por_duracion_real(numeros_compas, tiempo_por_compas, duraciones_por_compas)

    eventos_por_instrumento = {}
    for nota_id, lista in asignaciones.items():
        evento = notas_por_id[nota_id]
        compas = evento['compas']
        offset_local = evento['offset'] - offsets_inicio.get(compas, 0.0)
        for asignacion in lista:
            instrumento_id = asignacion['instrumento_id']
            octava = asignacion['octava']
            graces_transportadas = [
                {'pitch': _transportar_pitch_preservando_grafia(g['pitch'], octava), 'tipo': g['tipo']}
                for g in evento.get('graces', [])
            ]
            eventos_por_instrumento.setdefault(instrumento_id, {}).setdefault(compas, []).append({
                'offset_local': offset_local,
                'duracion': evento['duracion_ql'],
                'pitch': _transportar_pitch_preservando_grafia(evento['pitch'], octava),
                'graces': graces_transportadas,
            })

    score = music21.stream.Score()
    # Orden estable por el `orden`/nombre configurado en el admin -- no por el orden en
    # que el alumno prendió las secciones o arrastró notas, sin ningún criterio musical.
    instrumentos_ordenados = sorted(instrumentos_a_renderizar, key=lambda inst: (inst.orden, inst.nombre))
    for instrumento in instrumentos_ordenados:
        info = INSTRUMENTOS_ORQUESTACION_INFO[instrumento.clave_rango]
        parte = _armar_parte_orquestal_libre(
            instrumento.nombre, info['clase'], info['clave'],
            eventos_por_instrumento.get(instrumento.id, {}), numeros_compas, tiempo_por_compas, duraciones_por_compas, armadura,
        )
        score.insert(0, parte)

    score.atSoundingPitch = True
    score_escrito = score.toWrittenPitch()
    # Ver comentario equivalente en _generar_score_orquestal -- sin esto queda un
    # título "Music21 Fragment" Y un compositor "Music21" default visibles en el
    # panel de orquesta.
    score_escrito.insert(0, music21.metadata.Metadata())
    score_escrito.metadata.title = ''
    score_escrito.metadata.composer = ''

    exporter = music21.musicxml.m21ToXml.GeneralObjectExporter(score_escrito)
    return exporter.parse().decode('utf-8')


@login_required
def orquestacion_ejercicio_generar(request, fragmento_id):
    """
    Recibe las asignaciones (nota -> instrumento/octava) del ejercicio de pintado y
    devuelve el MusicXML de la partitura orquestal de 5 partes. No persiste nada en
    v1 — se genera y se devuelve en la respuesta como string, mismo patrón que
    original_musicxml/editado_musicxml en orquestador_fragmento_edicion (un futuro
    botón de descarga sería trivial: crear un Blob del string, sin tocar el backend).

    Nunca confía en pitch/offset/duración del cliente — solo en qué notaId citó y qué
    instrumento/octava eligió; todo lo demás se re-deriva de _notas_piano_para_ejercicio
    sobre el archivo real, igual que orquestacion_ejercicio_datos.
    """
    if not EJERCICIO_PINTADO_HABILITADO:
        return JsonResponse({'status': 'error', 'message': 'Este ejercicio está desactivado.'}, status=403)
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import FragmentoOrquestacion
    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)

    try:
        body = json.loads(request.body)
        asignaciones_crudas = body.get('asignaciones')
        if not isinstance(asignaciones_crudas, dict):
            raise ValueError('falta asignaciones')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Body inválido: se esperaba JSON con "asignaciones".'}, status=400)

    nombres_validos = {z['nombre'] for z in ZONAS_EJERCICIO_ORQUESTACION}
    asignaciones = {}
    for nota_id, lista_cruda in asignaciones_crudas.items():
        if not isinstance(lista_cruda, list) or not lista_cruda:
            return JsonResponse({'status': 'error', 'message': f'Asignación inválida para "{nota_id}": se esperaba una lista no vacía.'}, status=400)

        lista_validada = []
        instrumentos_vistos = set()
        for valor in lista_cruda:
            if not isinstance(valor, dict):
                return JsonResponse({'status': 'error', 'message': f'Asignación inválida para "{nota_id}".'}, status=400)
            instrumento = valor.get('instrumento')
            octava = valor.get('octava')
            if instrumento not in nombres_validos:
                return JsonResponse({'status': 'error', 'message': f'Instrumento inválido: {instrumento!r}.'}, status=400)
            if octava not in OCTAVAS_VALIDAS_EJERCICIO:
                return JsonResponse({'status': 'error', 'message': f'Octava inválida: {octava!r}.'}, status=400)
            if instrumento in instrumentos_vistos:
                return JsonResponse({
                    'status': 'error',
                    'message': f'"{nota_id}" repite el instrumento {instrumento!r} más de una vez — dato ambiguo.',
                }, status=400)
            instrumentos_vistos.add(instrumento)
            lista_validada.append({'instrumento': instrumento, 'octava': octava})
        asignaciones[nota_id] = lista_validada

    try:
        score_original = music21.converter.parse(fragmento.archivo.path)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo leer el archivo: {e}'}, status=500)

    notas_por_id = {n['id']: n for n in _notas_piano_para_ejercicio(score_original)}
    ids_desconocidos = [nid for nid in asignaciones if nid not in notas_por_id]
    if ids_desconocidos:
        return JsonResponse({
            'status': 'error',
            'message': f'{len(ids_desconocidos)} nota(s) no existen en este fragmento (ej. {ids_desconocidos[0]}).',
        }, status=400)

    if not asignaciones:
        return JsonResponse({'status': 'error', 'message': 'No hay ninguna nota asignada todavía.'}, status=400)

    try:
        musicxml = _generar_score_orquestal(score_original, notas_por_id, asignaciones)
    except Exception as e:
        logger.exception('orquestacion_ejercicio_generar: fallo armando la partitura orquestal')
        return JsonResponse({'status': 'error', 'message': f'No se pudo generar la partitura: {e}'}, status=500)

    return JsonResponse({'status': 'success', 'musicxml': musicxml})


def _validar_asignaciones_libres(asignaciones_crudas, instrumentos_habilitados):
    """
    Valida y normaliza `asignaciones` ({notaId: [{'instrumento_id','octava'}, ...]})
    tal como lo manda el cliente para el ejercicio libre -- nunca se confía en el body
    tal cual. Devuelve (asignaciones_validadas, None) si todo está bien, o (None,
    mensaje_de_error) si algo no pasa -- reusado tanto por
    orquestacion_libre_ejercicio_generar como por orquestacion_libre_ejercicio_guardar.
    """
    if not isinstance(asignaciones_crudas, dict):
        return None, 'Se esperaba un objeto para "asignaciones".'

    asignaciones = {}
    for nota_id, lista_cruda in asignaciones_crudas.items():
        if not isinstance(lista_cruda, list) or not lista_cruda:
            return None, f'Asignación inválida para "{nota_id}": se esperaba una lista no vacía.'

        lista_validada = []
        instrumentos_vistos = set()
        for valor in lista_cruda:
            if not isinstance(valor, dict):
                return None, f'Asignación inválida para "{nota_id}".'
            instrumento_id = valor.get('instrumento_id')
            octava = valor.get('octava')
            if instrumento_id not in instrumentos_habilitados:
                return None, f'Instrumento inválido o deshabilitado: {instrumento_id!r}.'
            if octava not in OCTAVAS_VALIDAS_EJERCICIO:
                return None, f'Octava inválida: {octava!r}.'
            if instrumento_id in instrumentos_vistos:
                return None, f'"{nota_id}" repite el instrumento {instrumento_id!r} más de una vez — dato ambiguo.'
            instrumentos_vistos.add(instrumento_id)
            lista_validada.append({'instrumento_id': instrumento_id, 'octava': octava})
        asignaciones[nota_id] = lista_validada
    return asignaciones, None


@login_required
def orquestacion_libre_ejercicio_generar(request, fragmento_id):
    """
    Mismo patrón exacto que orquestacion_ejercicio_generar, generalizado a
    instrumentos abiertos. Nunca confía en pitch/offset/duración del cliente --
    solo en qué notaId citó y qué instrumento_id/octava eligió (instrumento_id
    referencia la PK de InstrumentoHabilitadoOrquestacion, nunca un nombre/clave_rango
    mandado directo); todo lo demás se re-deriva de _notas_piano_para_ejercicio sobre
    el archivo real, igual que el ejercicio de pintado.

    A diferencia de la versión anterior (llamada una sola vez al final, con el botón
    "Ver orquestación"), este endpoint ahora se llama en vivo después de cada
    asignación o cada cambio de sección activa -- por eso `asignaciones` vacío ya NO es
    un error (es el estado inicial del pentagrama en blanco), y el body además manda
    `instrumento_ids_visibles`: los atriles de las secciones que el alumno tiene
    activas en ESE momento, que son los que hay que dibujar (con silencio si todavía no
    tienen ninguna nota) -- ver _generar_score_orquestal_libre.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import FragmentoOrquestacion, InstrumentoHabilitadoOrquestacion
    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)

    try:
        body = json.loads(request.body)
        asignaciones_crudas = body.get('asignaciones')
        ids_visibles_crudos = body.get('instrumento_ids_visibles')
        if not isinstance(asignaciones_crudas, dict) or not isinstance(ids_visibles_crudos, list):
            raise ValueError('falta asignaciones o instrumento_ids_visibles')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({
            'status': 'error',
            'message': 'Body inválido: se esperaba JSON con "asignaciones" e "instrumento_ids_visibles".',
        }, status=400)

    instrumentos_habilitados = {i.id: i for i in InstrumentoHabilitadoOrquestacion.objects.filter(activo=True)}

    ids_visibles_invalidos = [iid for iid in ids_visibles_crudos if iid not in instrumentos_habilitados]
    if ids_visibles_invalidos:
        return JsonResponse({
            'status': 'error',
            'message': f'Instrumento inválido o deshabilitado en instrumento_ids_visibles: {ids_visibles_invalidos[0]!r}.',
        }, status=400)
    if not ids_visibles_crudos:
        return JsonResponse({'status': 'error', 'message': 'No hay ninguna sección de instrumentos activa.'}, status=400)
    instrumentos_a_renderizar = [instrumentos_habilitados[iid] for iid in ids_visibles_crudos]

    asignaciones, error = _validar_asignaciones_libres(asignaciones_crudas, instrumentos_habilitados)
    if error:
        return JsonResponse({'status': 'error', 'message': error}, status=400)

    try:
        score_original = music21.converter.parse(fragmento.archivo.path)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo leer el archivo: {e}'}, status=500)

    notas_por_id = {n['id']: n for n in _notas_piano_para_ejercicio(score_original)}
    ids_desconocidos = [nid for nid in asignaciones if nid not in notas_por_id]
    if ids_desconocidos:
        return JsonResponse({
            'status': 'error',
            'message': f'{len(ids_desconocidos)} nota(s) no existen en este fragmento (ej. {ids_desconocidos[0]}).',
        }, status=400)

    try:
        musicxml = _generar_score_orquestal_libre(score_original, notas_por_id, asignaciones, instrumentos_a_renderizar)
    except Exception as e:
        logger.exception('orquestacion_libre_ejercicio_generar: fallo armando la partitura orquestal')
        return JsonResponse({'status': 'error', 'message': f'No se pudo generar la partitura: {e}'}, status=500)

    return JsonResponse({'status': 'success', 'musicxml': musicxml})


@login_required
def orquestacion_libre_ejercicio_guardar(request, fragmento_id):
    """
    Guarda (sobreescribe) el progreso del alumno en el ejercicio libre para este
    fragmento -- un solo estado vivo por alumno+fragmento (ProgresoOrquestacionLibre),
    no un historial de versiones; se guarda a mano vía un botón "Guardar" explícito
    en el frontend, nunca automático. Se guarda en la base (no en localStorage): mismo
    criterio que StudySession/SheetMusicProgress/RehearsalConfig para "progreso de un
    alumno en una pieza puntual" en el resto del sitio, y el volumen real es
    insignificante -- un JSONField chico por alumno+fragmento, nada comparable a lo
    que ya guarda ScoreAnalysis.

    Misma validación que orquestacion_libre_ejercicio_generar (nunca confía en el body
    tal cual, ni siquiera para guardar) para no dejar basura en la base.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    from .models import FragmentoOrquestacion, InstrumentoHabilitadoOrquestacion, ProgresoOrquestacionLibre
    fragmento = get_object_or_404(FragmentoOrquestacion, id=fragmento_id, activo=True)

    try:
        body = json.loads(request.body)
        asignaciones_crudas = body.get('asignaciones')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Body inválido: se esperaba JSON con "asignaciones".'}, status=400)

    instrumentos_habilitados = {i.id: i for i in InstrumentoHabilitadoOrquestacion.objects.filter(activo=True)}
    asignaciones, error = _validar_asignaciones_libres(asignaciones_crudas, instrumentos_habilitados)
    if error:
        return JsonResponse({'status': 'error', 'message': error}, status=400)

    try:
        score_original = music21.converter.parse(fragmento.archivo.path)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo leer el archivo: {e}'}, status=500)

    notas_por_id = {n['id']: n for n in _notas_piano_para_ejercicio(score_original)}
    ids_desconocidos = [nid for nid in asignaciones if nid not in notas_por_id]
    if ids_desconocidos:
        return JsonResponse({
            'status': 'error',
            'message': f'{len(ids_desconocidos)} nota(s) no existen en este fragmento (ej. {ids_desconocidos[0]}).',
        }, status=400)

    ProgresoOrquestacionLibre.objects.update_or_create(
        user=request.user, fragmento=fragmento,
        defaults={'asignaciones': asignaciones},
    )
    return JsonResponse({'status': 'success'})


@login_required
def biblioteca_list(request):
    from django.db.models import Q
    col_slug = request.GET.get('collection')
    favorites_only = request.GET.get('favorites') == 'true'
    query = request.GET.get('q', '').strip()

    scores = SheetMusic.objects.filter(oculto_en_biblioteca=False).order_by('-created_at')

    if col_slug:
        scores = scores.filter(collections__slug=col_slug)

    if favorites_only:
        scores = scores.filter(favorited_by__user=request.user)

    if query:
        scores = scores.filter(Q(title__icontains=query) | Q(composer__icontains=query))

    collections = Collection.objects.filter(mostrar_en_biblioteca=True)
    user_favorites = Favorite.objects.filter(user=request.user).values_list('sheet_music_id', flat=True)
    # "Abiertas hace poco" (sidebar del rediseño "Gabinete de estudio") -- reusa
    # SheetMusicProgress.last_practiced, que ya se actualiza solo (auto_now) cada
    # vez que se guarda progreso, no hace falta trackear nada nuevo.
    recientes = SheetMusicProgress.objects.filter(user=request.user).select_related('sheet_music').order_by('-last_practiced')[:5]

    context = {
        'scores': scores,
        'collections': collections,
        'user_favorites': user_favorites,
        'current_collection': col_slug,
        'favorites_only': favorites_only,
        'query': query,
        'recientes': recientes,
    }
    return render(request, 'trainer/biblioteca_list.html', context)

@login_required
def toggle_favorite(request, score_id):
    if request.method == 'POST':
        score = get_object_or_404(SheetMusic, id=score_id)
        fav, created = Favorite.objects.get_or_create(user=request.user, sheet_music=score)
        if not created:
            fav.delete()
            return JsonResponse({'status': 'removed'})
        return JsonResponse({'status': 'added'})
    return JsonResponse({'error': 'Invalid method'}, status=400)

@login_required
# @csrf_exempt deliberado, NO un descuido: se llama exclusivamente vía
# navigator.sendBeacon() en el handler de beforeunload de biblioteca_play.html, que por
# diseño del navegador no permite mandar headers custom (no hay forma de adjuntar
# X-CSRFToken a un sendBeacon). Impacto de un CSRF forjado acá es bajo -- la vista ya
# filtra user=request.user, así que lo peor que logra un atacante es loguear una
# sesión de estudio falsa a nombre de la víctima; no hay alcance a datos de otro
# usuario ni gasto de crédito. Decisión tomada en la auditoría de seguridad de la
# sesión, no reabrir sin revisar de nuevo el resto de las vistas @csrf_exempt del
# archivo (todas las demás SÍ perdieron el exempt).
@csrf_exempt
def log_study_session(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            score_id = data.get('score_id')
            duration_sec = data.get('duration_seconds', 0)
            bpm = data.get('bpm_used', 100)
            plays = data.get('play_count', 1)

            score = get_object_or_404(SheetMusic, id=score_id)
            
            # 1. Registrar sesión
            StudySession.objects.create(
                user=request.user,
                sheet_music=score,
                duration_seconds=duration_sec,
                bpm_used=bpm,
                play_count=plays
            )

            # 2. Actualizar Progreso Individual
            progress, _ = SheetMusicProgress.objects.get_or_create(user=request.user, sheet_music=score)
            progress.total_time_seconds += duration_sec
            progress.total_plays += plays
            
            # Simple cálculo: 10 plays = 100% o 10 minutos = 100%
            time_perc = min((progress.total_time_seconds / 600) * 100, 100)
            play_perc = min((progress.total_plays / 10) * 100, 100)
            progress.completion_percentage = int(max(time_perc, play_perc))
            progress.save()

            # 3. Actualizar Objetivos Diarios (Simple lógica global para TIME)
            today_goals = UserDailyGoal.objects.filter(user=request.user, date=timezone.now().date())
            for ug in today_goals:
                if ug.goal.goal_type == 'TIME' and not ug.is_completed:
                    ug.current_value += duration_sec // 60
                    if ug.current_value >= ug.goal.target_value:
                        ug.is_completed = True
                    ug.save()

            return JsonResponse({'status': 'ok'})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)
    return JsonResponse({'error': 'Invalid method'}, status=400)

@login_required
def biblioteca_play(request, score_id):
    sheet = get_object_or_404(SheetMusic, id=score_id)
    is_favorite = Favorite.objects.filter(user=request.user, sheet_music=sheet).exists()
    
    from .models import SheetMarker, SheetNote, Playlist, RehearsalConfig, MusicalProject, ProjectSection
    markers = SheetMarker.objects.filter(user=request.user, sheet_music=sheet)
    notes = SheetNote.objects.filter(user=request.user, sheet_music=sheet).order_by('-created_at')
    playlists = Playlist.objects.filter(user=request.user)
    rehearsal_configs = RehearsalConfig.objects.filter(user=request.user, sheet_music=sheet)
    
    project_id = request.GET.get('project_id')
    active_project = None
    project_sections = []
    if project_id:
        active_project = MusicalProject.objects.filter(id=project_id, user=request.user, sheet_music=sheet).first()
        if active_project:
            project_sections = ProjectSection.objects.filter(project=active_project)
    
    return render(request, 'trainer/biblioteca_play.html', {
        'sheet': sheet,
        'is_favorite': is_favorite,
        'markers': markers,
        'notes': notes,
        'playlists': playlists,
        'rehearsal_configs': rehearsal_configs,
        'active_project': active_project,
        'project_sections': project_sections,
    })


@login_required
def biblioteca_archivo(request, score_id):
    """
    Sirve el contenido crudo del xml_file -- mismo motivo que
    orquestacion_ejercicio_archivo: en PythonAnywhere /media/ se sirve por fuera de
    Django (Apache/nginx), sin @login_required, así que resolver esto vía MEDIA_URL
    directo (como hacía antes biblioteca_play.html) dejaba cualquier partitura de la
    Biblioteca descargable sin sesión -- confirmado en la práctica, no solo en teoría.
    Sin filtro por user=: SheetMusic es un recurso compartido de la Biblioteca (no
    privado de un usuario), @login_required es exactamente el mismo nivel de
    protección que ya tiene la propia página de biblioteca_play.
    """
    sheet = get_object_or_404(SheetMusic, id=score_id)

    extension = pathlib.Path(sheet.xml_file.name).suffix.lower()
    content_type = 'application/vnd.recordare.musicxml' if extension == '.mxl' else 'application/vnd.recordare.musicxml+xml'

    return FileResponse(
        sheet.xml_file.open('rb'),
        content_type=content_type,
        filename=sheet.xml_file.name,
    )


def _secuencia_compases_canonica(score):
    """
    Determina el orden de EJECUCIÓN de números de compás (repeticiones/voltas ya
    resueltas), de forma robusta ante un caso real confirmado con music21: la barra de
    repetición no siempre queda marcada en TODAS las partes de una partitura de piano a
    dos manos -- algunos exportadores de MusicXML solo la escriben en una de las dos
    (aunque visualmente la barra atraviesa las dos pentagramas del sistema). Si se llama
    a expandRepeats() sobre cada parte por separado con SUS propias barras, la parte sin
    la marca queda sin expandir mientras la otra sí -- y las dos manos quedan
    completamente desalineadas al reconstruir (síntoma real reportado: "primero suena
    la mano derecha, después la izquierda", a los saltos).

    Se expande cada parte por separado y se usa como canónica la secuencia de números de
    compás de la que ganó MÁS compases al expandir -- esa es la que capturó la
    repetición real. Con partituras bien formadas (marcada igual en todas las partes, o
    sin repeticiones en absoluto) todas las secuencias coinciden, da lo mismo cuál se
    elija.
    """
    secuencias = []
    for part in score.parts:
        parcial = music21.stream.Score()
        parcial.insert(0, part)
        try:
            expandido = parcial.expandRepeats()
            medidas = list(expandido.parts[0].getElementsByClass(music21.stream.Measure))
            secuencias.append([m.number for m in medidas])
        except Exception:
            secuencias.append([m.number for m in part.getElementsByClass(music21.stream.Measure)])

    if not secuencias:
        return []
    return max(secuencias, key=len)


# Palabras/abreviaturas de cambio de tempo reconocidas -- music21 NO reconstruye un
# TempoText real al reimportar un MusicXML exportado con solo texto libre (confirmado
# con una prueba real: "allargando" insertado como TempoText sale como <direction><words>
# al exportar, pero vuelve a entrar como music21.expressions.TextExpression genérico, no
# como TempoIndication). Por eso se clasifica el TEXTO de cualquier TextExpression contra
# esta lista en vez de buscar TempoIndication -- es la forma real en que estas marcas
# sobreviven un roundtrip de MusicXML (y como las exportan MuseScore/Finale/Sibelius en la
# práctica, que es lo que sube el usuario). Sin objetivo numérico de BPM en ninguna de
# estas palabras -- son indicaciones interpretativas, no un tempo exacto -- así que el
# efecto en la reproducción es una rampa aproximada (ver TEMPO_RALENTAR_FACTOR/ACELERAR_FACTOR
# donde se aplica), no un valor calculado del MusicXML.
TEXTOS_TEMPO_RALENTAR = ('ritardando', 'rit.', 'rit', 'rallentando', 'rall.', 'rall', 'allargando', 'allarg.', 'allarg',
                          'ritenuto', 'riten.', 'meno mosso', 'calando', 'smorzando')
TEXTOS_TEMPO_ACELERAR = ('accelerando', 'accel.', 'accel', 'stringendo', 'string.', 'più mosso', 'piu mosso')
TEXTOS_TEMPO_A_TEMPO = ('a tempo', 'tempo primo', 'tempo i', 'in tempo')

# "cresc."/"dim." escritos como TEXTO + línea punteada (<words>+<dashes>) en vez de un
# hairpin <wedge> -- una forma de notación real y distinta (confirmada con un archivo de
# MuseScore) que music21 importa como un music21.expressions.TextExpression SUELTO más un
# music21.spanner.Line (lineType='dashed'), NO como music21.dynamics.Crescendo/Diminuendo
# -- así que sin este reconocimiento aparte, la sección _contexto_expresivo_familia() que
# solo busca Crescendo/Diminuendo los pasaba por alto por completo (a diferencia de un
# <wedge>, que sí produce esa clase).
TEXTOS_DINAMICA_CRESCENDO = ('crescendo', 'cresc.', 'cresc')
TEXTOS_DINAMICA_DIMINUENDO = ('diminuendo', 'dim.', 'dim', 'decrescendo', 'decresc.', 'decresc')


def _clasificar_texto_dinamica(texto):
    """'cresc.' -> 'crescendo', 'dim.' -> 'diminuendo', cualquier otro texto -> None."""
    t = texto.strip().lower().rstrip('.')
    for candidatos, tipo in ((TEXTOS_DINAMICA_CRESCENDO, 'crescendo'), (TEXTOS_DINAMICA_DIMINUENDO, 'diminuendo')):
        for c in candidatos:
            c_sin_punto = c.rstrip('.')
            if t == c_sin_punto or t.startswith(c_sin_punto + ' '):
                return tipo
    return None


def _clasificar_texto_tempo(texto):
    """'allargando' -> 'ralentar', 'accel.' -> 'acelerar', 'a tempo' -> 'a_tempo', cualquier
    otro texto -> None (no es una marca de tempo, es una indicación de otro tipo -- dedo,
    articulación en palabras, etc., y no debe tocar el tempo de reproducción)."""
    t = texto.strip().lower().rstrip('.')
    for candidatos, tipo in ((TEXTOS_TEMPO_A_TEMPO, 'a_tempo'), (TEXTOS_TEMPO_RALENTAR, 'ralentar'), (TEXTOS_TEMPO_ACELERAR, 'acelerar')):
        for c in candidatos:
            c_sin_punto = c.rstrip('.')
            if t == c_sin_punto or t.startswith(c_sin_punto + ' '):
                return tipo
    return None


def _familias_de_partes(score):
    """
    Agrupa las partes del score en "familias": partes que en realidad son distintos
    pentagramas de UN MISMO instrumento (típicamente piano a dos manos, exportado como
    <staves>2</staves> dentro de un solo <part> de MusicXML -- music21 las separa en dos
    Part/PartStaff independientes al parsear, agrupadas bajo un music21.layout.StaffGroup).

    Necesario porque, confirmado con un archivo real de MuseScore, los spanners derivados
    de <direction> (crescendo/diminuendo, <wedge>) NO quedan anclados de forma confiable
    al PartStaff que indica su propio <staff> -- terminan colgando del PRIMER PartStaff
    del grupo sin importar a cuál pentagrama pertenecen en realidad las notas que
    encierran, y esas notas sí viven en el OTRO PartStaff. Antes de esta función,
    _contexto_expresivo_parte() calculaba getOffsetInHierarchy(part) contra la parte
    donde se ENCONTRÓ el spanner (no contra la que realmente contiene sus notas
    encerradas) -- para este archivo real eso tiraba
    `music21.sites.SitesException: ... is not in hierarchy of ...`, capturada en
    biblioteca_secuencia_ejecucion() como 'sin_soporte' y descartando TODA la
    reproducción expresiva (no solo crescendo/diminuendo) para la pieza entera.

    Devuelve {id(part): id(parte_lider_de_su_familia)}. Compartir un único contexto
    expresivo por familia es también más correcto musicalmente, no solo un parche
    técnico: una dinámica escrita una vez arriba del pentagrama de piano aplica a las
    DOS manos, no solo a la mano donde está impresa.
    """
    partes = list(score.parts)
    familia_de = {}
    for sg in score.recurse().getElementsByClass(music21.layout.StaffGroup):
        miembros = [el for el in sg.getSpannedElements() if el in partes]
        if len(miembros) < 2:
            continue
        lider = id(miembros[0])
        for m in miembros:
            familia_de[id(m)] = lider
    for part in partes:
        familia_de.setdefault(id(part), id(part))
    return familia_de


def _contexto_expresivo_familia(partes_familia, score):
    """
    Igual que antes, pero recibe la LISTA de pentagramas de una misma familia/instrumento
    (ver _familias_de_partes) en vez de una sola parte, y resuelve TODOS los offsets
    contra `score` (nunca contra una `part` puntual) -- score es el ancestro común de
    cualquier PartStaff de la familia, así que getOffsetInHierarchy(score) nunca falla
    aunque un spanner haya quedado anclado al PartStaff "equivocado" (ver
    _familias_de_partes). Devuelve:
      - velocity_en(offset_en_score): función que da la velocity (0.0-1.0) resuelta en
        cualquier punto -- dinámicas instantáneas (p/mf/f, escalón) + reguladores
        (crescendo/diminuendo, interpolados linealmente dentro de su rango).
      - cambios_tempo: lista de {offset, compas, tipo, texto} para las marcas de tempo
        reconocidas (ver _clasificar_texto_tempo).
    """
    pasos = []  # (offset, velocity) -- dinámicas instantáneas, comportamiento tipo "escalón"
    for part in partes_familia:
        for d in part.recurse().getElementsByClass(music21.dynamics.Dynamic):
            if d.getContextByClass(music21.stream.Measure) is None:
                continue
            pasos.append((float(d.getOffsetInHierarchy(score)), d.volumeScalar))
    pasos.sort(key=lambda x: x[0])
    offsets_paso = [p[0] for p in pasos]

    def velocity_escalon_en(offset):
        idx = bisect.bisect_right(offsets_paso, offset) - 1
        if idx < 0:
            return 0.55  # mf por defecto -- sin ninguna dinámica escrita antes de este punto
        return pasos[idx][1]

    reguladores = []  # crescendo/diminuendo, resueltos a (offset_ini, offset_fin, vel_ini, vel_fin)
    spanners_vistos = set()  # id() de spanners ya procesados -- un mismo spanner puede
    # aparecer en el recurse() de más de un pentagrama de la familia (ver _familias_de_partes).
    for part in partes_familia:
        for span in part.recurse().getElementsByClass(music21.spanner.Spanner):
            if not isinstance(span, (music21.dynamics.Crescendo, music21.dynamics.Diminuendo)):
                continue
            if id(span) in spanners_vistos:
                continue
            spanners_vistos.add(id(span))
            elementos = span.getSpannedElements()
            if len(elementos) < 2:
                continue
            primero, ultimo = elementos[0], elementos[-1]
            if primero.getContextByClass(music21.stream.Measure) is None or ultimo.getContextByClass(music21.stream.Measure) is None:
                continue
            offset_ini = float(primero.getOffsetInHierarchy(score))
            offset_fin = float(ultimo.getOffsetInHierarchy(score))
            vel_ini = velocity_escalon_en(offset_ini)
            # Si justo después del regulador hay una marca explícita distinta de la que regía
            # al empezar (un f/p nuevo escrito ahí), se interpola HACIA esa -- lo más fiel a lo
            # que el compositor quiso. Si no hay ninguna marca nueva ahí (el caso común: un
            # crescendo sin dinámica de destino escrita), se aproxima con un empujón fijo en la
            # dirección del regulador.
            vel_fin_si_hay_marca = velocity_escalon_en(offset_fin + 0.001)
            if abs(vel_fin_si_hay_marca - vel_ini) > 0.001:
                vel_fin = vel_fin_si_hay_marca
            else:
                delta = 0.2 if isinstance(span, music21.dynamics.Crescendo) else -0.2
                vel_fin = max(0.05, min(1.0, vel_ini + delta))
            reguladores.append((offset_ini, offset_fin, vel_ini, vel_fin))

    # "cresc."/"dim." como TEXTO + línea punteada en vez de <wedge> (ver
    # _clasificar_texto_dinamica): music21 los importa como un TextExpression suelto más
    # un spanner.Line con lineType='dashed' -- dos objetos SIN vínculo directo entre sí
    # (vienen del mismo <direction> en el XML, pero no queda registrado). Se emparejan acá
    # por heurística: el primer spanner.Line punteado, todavía no usado, que arranca en el
    # MISMO compás que el texto -- suficiente para el caso real (una marca de este tipo
    # por compás) sin necesidad de que music21 exponga ese vínculo.
    lineas_dashed_disponibles = []
    for part in partes_familia:
        for span in part.recurse().getElementsByClass(music21.spanner.Line):
            if getattr(span, 'lineType', None) != 'dashed' or id(span) in spanners_vistos:
                continue
            elementos = span.getSpannedElements()
            if len(elementos) < 2:
                continue
            primero, ultimo = elementos[0], elementos[-1]
            if primero.getContextByClass(music21.stream.Measure) is None or ultimo.getContextByClass(music21.stream.Measure) is None:
                continue
            lineas_dashed_disponibles.append((span, primero, ultimo))

    for part in partes_familia:
        for te in part.recurse().getElementsByClass(music21.expressions.TextExpression):
            tipo_dinamica = _clasificar_texto_dinamica(te.content)
            if not tipo_dinamica:
                continue
            m_texto = te.getContextByClass(music21.stream.Measure)
            if m_texto is None:
                continue
            candidata = None
            for span, primero, ultimo in lineas_dashed_disponibles:
                if id(span) in spanners_vistos:
                    continue
                if primero.getContextByClass(music21.stream.Measure) is m_texto:
                    candidata = (span, primero, ultimo)
                    break
            if candidata is None:
                continue
            span, primero, ultimo = candidata
            spanners_vistos.add(id(span))
            offset_ini = float(primero.getOffsetInHierarchy(score))
            offset_fin = float(ultimo.getOffsetInHierarchy(score))
            vel_ini = velocity_escalon_en(offset_ini)
            vel_fin_si_hay_marca = velocity_escalon_en(offset_fin + 0.001)
            if abs(vel_fin_si_hay_marca - vel_ini) > 0.001:
                vel_fin = vel_fin_si_hay_marca
            else:
                delta = 0.2 if tipo_dinamica == 'crescendo' else -0.2
                vel_fin = max(0.05, min(1.0, vel_ini + delta))
            reguladores.append((offset_ini, offset_fin, vel_ini, vel_fin))

    def velocity_en(offset):
        for offset_ini, offset_fin, vel_ini, vel_fin in reguladores:
            if offset_ini <= offset <= offset_fin:
                span_total = offset_fin - offset_ini
                ratio = (offset - offset_ini) / span_total if span_total > 0 else 1.0
                return vel_ini + (vel_fin - vel_ini) * ratio
        return velocity_escalon_en(offset)

    cambios_tempo = []
    textos_vistos = set()
    for part in partes_familia:
        for te in part.recurse().getElementsByClass(music21.expressions.TextExpression):
            if id(te) in textos_vistos:
                continue
            textos_vistos.add(id(te))
            m = te.getContextByClass(music21.stream.Measure)
            if m is None:
                continue
            tipo = _clasificar_texto_tempo(te.content)
            if tipo:
                # offset_en_compas (relativo a SU propio compás), no offset_en_score -- se
                # ancla después contra offset_global_por_compas (ver _eventos_ejecucion), el
                # mismo mecanismo que usan las notas para ubicarse en el timeline real de
                # ejecución.
                cambios_tempo.append({
                    'compas': m.number, 'offset_en_compas': float(te.getOffsetInHierarchy(m)),
                    'tipo': tipo, 'texto': te.content,
                })

    return velocity_en, cambios_tempo


def _compases_con_fermata_de_barra(xml_file_field):
    """
    Escanea el MusicXML crudo (sin pasar por music21) buscando <barline><fermata>, y
    devuelve el conjunto de números de compás que terminan con esa marca.

    Necesario porque music21 directamente NO importa un calderón adjunto a una barra de
    compás -- confirmado leyendo su propio código fuente (musicxml/xmlToM21.py,
    xmlToBarline(): nunca procesa <fermata>, hay un comentario "TODO: segno, coda,
    fermata" en esa misma función). Solo importa <note><notations><fermata> (sobre una
    nota), vía una ruta de parseo totalmente distinta. Un calderón de "sostener el
    acorde/nota final" se escribe muy comúnmente así -- sobre la barra final, a veces
    junto con un signo de repetición, como en un archivo real de MuseScore usado para
    probar esto -- y quedaba completamente ignorado sin este escaneo aparte.

    Soporta .mxl (zip) igual que el resto de este archivo -- SheetMusic.xml_file no está
    cifrado en disco (a diferencia de ScoreAnalysis.score_file), así que .open('rb') lee
    el contenido real directo.
    """
    with xml_file_field.open('rb') as f:
        contenido = f.read()
    extension = pathlib.Path(xml_file_field.name).suffix.lower()

    if extension == '.mxl':
        xml_bytes = None
        with zipfile.ZipFile(io.BytesIO(contenido)) as zf:
            for nombre_interno in zf.namelist():
                if 'META-INF' in nombre_interno:
                    continue
                if pathlib.Path(nombre_interno).suffix.lower() not in ('.musicxml', '.xml'):
                    continue
                xml_bytes = zf.read(nombre_interno)
                break
        if xml_bytes is None:
            return set()
    else:
        xml_bytes = contenido

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return set()

    compases = set()
    for measure in root.iter('measure'):
        numero = measure.get('number')
        if numero is None:
            continue
        for barline in measure.findall('barline'):
            if barline.find('fermata') is not None:
                try:
                    compases.add(int(numero))
                except ValueError:
                    pass
                break
    return compases


# Ornamentos que music21 sabe "realizar" (convertir el símbolo en la secuencia real de
# notas que hay que sonar): Trill (el símbolo "tr", incluye las subclases
# HalfStepTrill/WholeStepTrill), Turn/InvertedTurn (el grupeto), GeneralMordent (incluye
# Mordent/InvertedMordent). isinstance contra la clase base alcanza para las subclases.
_TIPOS_ORNAMENTO_REALIZABLES = (
    music21.expressions.Trill,
    music21.expressions.Turn,
    music21.expressions.InvertedTurn,
    music21.expressions.GeneralMordent,
)


def _realizar_ornamento_si_corresponde(el):
    """
    Si `el` (una Note -- nunca Chord, Ornament.realize() no acepta acordes) tiene
    encima un símbolo de ornamento realizable (ver _TIPOS_ORNAMENTO_REALIZABLES), lo
    convierte en la secuencia real de notas cortas que hay que sonar en lugar de (o
    además de) la nota escrita. Bug real reportado: un trino/grupeto/mordente escrito
    SOLO como símbolo (sin grace notes a mano, solo el "tr" o el grupeto arriba de la
    nota) nunca sonaba -- se veía el símbolo en la partitura pero la nota principal
    sonaba sola y sostenida, sin ningún adorno real.

    Devuelve una lista de {'pitch', 'ps', 'offset_ql', 'duracion_ql'} que en conjunto
    cubren exactamente la duración de `el` (offset_ql relativo al offset de `el`), o
    [] si no hay ningún ornamento realizable encima, o si music21 no pudo realizarlo
    (ExpressionException -- típicamente la nota es demasiado corta para el ornamento).
    Ese [] hace que el caller trate la nota como si no tuviera ornamento -- sigue
    sonando simple y sostenida, exactamente como antes de este fix; nunca se rompe la
    reproducción de la pieza entera por un adorno puntual que no se pudo realizar.
    """
    ornamento = next((e for e in el.expressions if isinstance(e, _TIPOS_ORNAMENTO_REALIZABLES)), None)
    if ornamento is None:
        return []
    try:
        pre, principal, post = ornamento.realize(el)
        piezas = list(pre) + ([principal] if principal is not None else []) + list(post)
        resultado = []
        acumulado = 0.0
        for pieza in piezas:
            resultado.append({
                'pitch': pieza.pitch.nameWithOctave, 'ps': pieza.pitch.ps,
                'offset_ql': round(float(acumulado), 6), 'duracion_ql': round(float(pieza.duration.quarterLength), 6),
            })
            acumulado += pieza.duration.quarterLength
        return resultado
    except Exception:
        return []


def _eventos_ejecucion(score, sheet_xml_file=None):
    """
    Arma la secuencia de EJECUCIÓN (orden real en que suena la pieza, con
    repeticiones/voltas expandidas) a partir del score ORIGINAL sin expandir, guiándose
    por _secuencia_compases_canonica() -- no por Score.expandRepeats() directo, que
    puede desalinear partes (ver esa función). Para cada compás de la secuencia
    canónica, se busca ese número de compás en CADA parte del score original (por
    número, no por posición) y se recorren juntas -- si una parte no tiene una segunda
    ocurrencia física de un compás repetido (porque nunca tuvo la barra marcada), se
    reusa su única copia, que es exactamente lo correcto: esa mano suena igual las dos
    veces.

    Un registro por altura real que suena, agrupadas por paso_ejecucion (una parada
    rítmica -- varias alturas comparten paso_ejecucion si suenan juntas, sea por acorde
    o por varias partes coincidiendo en el mismo tiempo). paso_en_compas identifica la
    parada DENTRO de su compás (se reinicia en cada ocurrencia, incluidas las
    repeticiones) -- es lo que el frontend usa para ubicar la parada exacta sin comparar
    offsets flotantes contra el recorrido del cursor de OSMD.

    Grace notes (duration.isGrace, no quarterLength==0 -- mismo criterio que
    _notas_piano_para_ejercicio): SÍ viajan en la secuencia acá (a diferencia de esa
    función, que las agrupa como adorno de un instrumento) porque tienen que sonar.
    Comparten paso_en_compas con la nota principal que las sigue -- no consumen una
    parada propia, porque el cursor de OSMD tampoco se mueve por ellas.

    Ligaduras de prolongación (note.tie, type start/continue/stop -- no chequeado antes,
    causaba que la nota se reatacara en cada segmento en vez de sonar prolongada): la
    nota que ABRE la ligadura se emite normal y queda "abierta"; cada segmento que la
    continúa NO se emite como ataque nuevo -- se le suma su duracion_ql a la nota que
    abrió la ligadura, y se marca es_ligadura_continuacion=True para que el frontend
    sepa que existe (la sigue usando para mover el cursor) pero no la dispare ni la
    ilumine, porque ya forma parte del sonido de la nota original. Clave por (parte,
    altura) -- dos manos pueden ligar la misma altura al mismo tiempo sin confundirse
    entre sí. Simplificación deliberada: se usa el tie del Chord/Note completo, no por
    altura individual dentro de un acorde (igual nivel de simplificación que el resto de
    esta función, que ya trata la duración de un acorde como una sola).
    """
    secuencia_canonica = _secuencia_compases_canonica(score)
    if not secuencia_canonica:
        return [], [], []

    partes = list(score.parts)
    medidas_por_parte = []
    for part in partes:
        mapa = {}
        for m in part.getElementsByClass(music21.stream.Measure):
            mapa.setdefault(m.number, []).append(m)
        medidas_por_parte.append(mapa)

    # Contexto expresivo (dinámicas/reguladores -> velocity resuelta, y marcas de tempo en
    # texto) calculado UNA vez por FAMILIA de partes (ver _familias_de_partes -- pentagramas
    # del mismo instrumento comparten un único contexto), sobre el score sin expandir -- ver
    # _contexto_expresivo_familia(). velocity_funcs[idx_parte] es la función de consulta de
    # la familia a la que pertenece esa parte; cambios_tempo se junta de TODAS las familias
    # (una marca de tempo suele estar en una sola parte, pero no hay garantía de cuál).
    familia_de = _familias_de_partes(score)
    familias = {}
    for part in partes:
        familias.setdefault(familia_de[id(part)], []).append(part)
    velocity_por_familia = {}
    cambios_tempo = []
    for lider, miembros in familias.items():
        velocity_en, cambios_tempo_familia = _contexto_expresivo_familia(miembros, score)
        velocity_por_familia[lider] = velocity_en
        cambios_tempo.extend(cambios_tempo_familia)
    velocity_funcs = [velocity_por_familia[familia_de[id(part)]] for part in partes]

    compases_fermata_barra = _compases_con_fermata_de_barra(sheet_xml_file) if sheet_xml_file is not None else set()
    ultima_ocurrencia_fermata_barra = {}
    if compases_fermata_barra:
        for indice, compas_num in enumerate(secuencia_canonica):
            if compas_num in compases_fermata_barra:
                ultima_ocurrencia_fermata_barra[compas_num] = indice

    eventos = []
    paso_ejecucion = -1
    ocurrencias_usadas = [dict() for _ in partes]  # por parte: {numero_compas: cuántas veces ya se usó}
    ligadura_abierta = {}  # (idx_parte, ps) -> evento (dict, ya en `eventos`) que se sigue extendiendo
    # offset_global al INICIO de cada compás, en su primera ocurrencia -- para anclar
    # cambios_tempo (que solo conoce compás+offset impreso) al timeline real de ejecución.
    # setdefault a propósito: si el compás se repite, la marca de tempo (casi siempre al
    # final de la pieza, fuera de cualquier repetición) se ancla a su primera aparición.
    offset_global_por_compas = {}
    # Calderón: cada nota marcada como fermata empuja este acumulador (ver más abajo, donde
    # se suma a la duración real de esa nota) -- todo lo que suena DESPUÉS arranca más
    # tarde en la misma proporción, sin tener que recalcular el resto del timeline.
    retraso_extra = 0.0

    # offset_global: posición absoluta en negras desde el INICIO de la ejecución (repeticiones
    # ya contadas como tiempo real transcurrido). Es el reemplazo del truco anterior del
    # frontend de acumular `time += max(duración de las notas del paso)` -- ese cálculo se
    # rompe apenas un paso tiene una nota de duración larga sonando en simultáneo con una más
    # corta que ataca antes que termine (larga tapa a la corta, o -- el caso real que lo
    # confirmó -- una ligadura: el segmento de continuación tiene su PROPIA duración local
    # larga aunque no representa un ataque nuevo, e igual competía por el "máximo" e inflaba
    # el avance del timeline). offset_global se ancla directo a la aritmética real de
    # duraciones de compás (barDuration, la duración nominal según el compás vigente, no el
    # contenido) -- exactamente el mismo principio que ya usa sin heurísticas el camino
    # IMPRESO (ts.RealValue de OSMD, un timestamp absoluto real).
    offset_global = 0.0

    # Offsets donde la secuencia de EJECUCIÓN salta hacia atrás (vuelve a repetir una
    # sección ya tocada) -- se detecta simplemente porque el número de compás siguiente es
    # MENOR que el anterior en secuencia_canonica (ya expandida). El frontend usa esto para
    # no dejar que una rampa de tempo en curso (ritardando/accelerando/allargando, ver
    # cambios_tempo) se filtre hacia la repetición: sin esto, una marca así cerca del final
    # de una sección repetida -- caso real reportado: "allarg." justo antes de la barra de
    # repetición -- queda con su rampa de bpm sin ningún límite después (no hay otra marca
    # de tempo más adelante que la acote), así que sigue ralentizando durante TODA la vuelta
    # de la repetición en vez de sonar de nuevo al tempo normal.
    saltos_repeticion = []

    # Buffer de graces pendientes de flushear -- vive AFUERA del loop de compases a
    # proposito (bug real reportado: el cierre de un trino escrito como 2 grace notes al
    # final de un compas, sin ninguna nota real despues DENTRO de ese mismo compas, no
    # sonaba). Antes se reiniciaba en cada iteracion de compas, asi que graces colgando
    # al final de un compas se descartaban en silencio apenas el loop pasaba al compas
    # siguiente -- un cierre de trino/mordente/grupeto que resuelve justo en la barra,
    # contra la primera nota del compas siguiente, es un caso comun, no un borde raro (a
    # diferencia de _notas_piano_para_ejercicio(), donde ese mismo descarte SI es una
    # simplificacion aceptada a proposito -- ver su docstring, esa funcion no necesita
    # que el adorno realmente suene). Cada entrada guarda tambien su propio
    # paso_ejecucion/compas_num/paso_en_compas/offset_global_evento (ademas de
    # pitch/ps) para el flush final de mas abajo, por si las graces son literalmente las
    # ultimas notas de la pieza y no hay ninguna nota real despues en ningun compas.
    graces_pendientes = []

    for indice_compas, compas_num in enumerate(secuencia_canonica):
        # + retraso_extra: si un calderón en un compás ANTERIOR ya corrió el timeline, una
        # marca de tempo que arranca acá tiene que anclarse a la posición YA corrida, no a
        # la posición nominal sin calderón (si no, quedaría antes de donde en realidad
        # empieza a sonar este compás).
        offset_inicio_compas_actual = round(offset_global + retraso_extra, 6)
        if indice_compas > 0 and compas_num < secuencia_canonica[indice_compas - 1]:
            saltos_repeticion.append(offset_inicio_compas_actual)
        offset_global_por_compas.setdefault(compas_num, offset_inicio_compas_actual)
        entradas = []
        duracion_compas = None
        for idx_parte, mapa in enumerate(medidas_por_parte):
            opciones = mapa.get(compas_num)
            if not opciones:
                continue
            ocurrencia = ocurrencias_usadas[idx_parte].get(compas_num, 0)
            m = opciones[ocurrencia] if ocurrencia < len(opciones) else opciones[-1]
            ocurrencias_usadas[idx_parte][compas_num] = ocurrencia + 1
            if duracion_compas is None:
                # barDuration = duración nominal del compás según el compás vigente (heredado
                # por contexto si este compás puntual no trae su propio <time>), no la suma
                # del contenido real -- correcto incluso si el compás está incompleto/raro.
                duracion_compas = float(m.barDuration.quarterLength)

            for el in m.recurse().notes:
                if isinstance(el, music21.harmony.Harmony):
                    # Cifrado (ChordSymbol, ej. "F"/"Am7" escrito arriba del pentagrama):
                    # music21.harmony.Harmony hereda de music21.chord.Chord (mismo pitches
                    # de las notas que forman el acorde), así que sin este chequeo el
                    # isinstance(el, Chord) de abajo lo confunde con un acorde real que
                    # SUENA -- entra a la secuencia con quarterLength 0 (duración por
                    # defecto de un cifrado) y duplicado (a menudo el cifrado se repite
                    # arriba de cada pentagrama del sistema). Síntoma real confirmado con
                    # un archivo de un usuario: notas fantasma de duración 0 intercaladas
                    # con las reales, deformando el audio y desalineando las manos.
                    continue
                if isinstance(el, music21.chord.Chord):
                    pitches = el.pitches
                elif isinstance(el, music21.note.Note):
                    pitches = [el.pitch]
                else:
                    continue
                offset_en_compas = el.getOffsetInHierarchy(m)
                tie_tipo = el.tie.type if el.tie is not None else None
                # Solo Note (nunca Chord, ver _realizar_ornamento_si_corresponde) y solo si
                # no es ya una grace note (una grace con un símbolo de ornamento encima es
                # un caso raro sin resolver -- se deja sonar como grace simple, sin adorno).
                ornamento_info = (
                    _realizar_ornamento_si_corresponde(el)
                    if isinstance(el, music21.note.Note) and not el.duration.isGrace
                    else []
                )
                entradas.append((offset_en_compas, el.duration.isGrace, pitches, el.duration.quarterLength, idx_parte, tie_tipo, el, ornamento_info))

        # Ordenado por offset -- se combinan elementos de partes DISTINTAS (measure
        # objects distintos), así que no hay garantía de orden entre ellas sin ordenar a mano.
        entradas.sort(key=lambda e: (e[0], e[1]))

        # Calderón de BARRA (ver _compases_con_fermata_de_barra -- music21 no lo importa
        # como Fermata en ninguna nota, así que se aplica acá a mano): solo en la ÚLTIMA
        # ocurrencia de este compás dentro de la secuencia canónica (si hay repetición, el
        # calderón de la barra final es el gesto de cierre de la pieza, no algo a sostener
        # también en la vuelta de la repetición).
        es_ultima_ocurrencia_fermata_barra = ultima_ocurrencia_fermata_barra.get(compas_num) == indice_compas

        paso_en_compas = -1
        offset_actual = None
        # Atraso acumulado por calderón(es) del paso rítmico que se está por dejar atrás --
        # se aplica UNA vez a retraso_extra recién al cambiar de paso (no elemento por
        # elemento): si varias notas simultáneas comparten el mismo calderón (ej. el acorde
        # final con las dos manos), sumar el atraso de cada una por separado correría a una
        # respecto de la otra, rompiendo la simultaneidad entre ellas. Se toma el máximo de
        # las duraciones involucradas, no la suma.
        retraso_pendiente_paso = 0.0
        for offset_en_compas, es_grace, pitches, duracion, idx_parte, tie_tipo, el, ornamento_info in entradas:
            if not es_grace and offset_en_compas != offset_actual:
                retraso_extra = round(retraso_extra + retraso_pendiente_paso, 6)
                retraso_pendiente_paso = 0.0
                offset_actual = offset_en_compas
                paso_en_compas += 1
                paso_ejecucion += 1

            # float() acá también -- offset_en_compas puede ser Fraction por el mismo motivo
            # que duracion (tresillos), y offset_global_evento viaja en el JSON. retraso_extra
            # (ver calderón más abajo) se suma acá -- todo lo que suena después de un calderón
            # arranca corrido esa misma cantidad, sin recalcular nada retroactivo.
            offset_global_evento = round(offset_global + float(offset_en_compas) + retraso_extra, 6)

            if es_grace:
                for p in pitches:
                    graces_pendientes.append({
                        'pitch': p.nameWithOctave, 'ps': p.ps,
                        # Solo se usan si esta grace nunca encuentra una nota real después
                        # (ver el flush final, más abajo) -- el flush normal (unas líneas
                        # más abajo, cuando SÍ aparece una nota real) sigue usando el
                        # paso_ejecucion/compas_num/paso_en_compas/offset_global_evento
                        # vigentes en ESE momento, no estos.
                        'paso_ejecucion': paso_ejecucion, 'compas_num': compas_num,
                        'paso_en_compas': paso_en_compas, 'offset_global_evento': offset_global_evento,
                    })
                continue

            # Contexto expresivo de ESTE elemento (chord/note completo -- articulaciones y
            # calderón aplican al elemento entero, no a una altura suelta dentro de un
            # acorde). offset_en_score se resuelve contra `score` (no contra `m`, que puede
            # ser una ocurrencia física repetida, ni contra `partes[idx_parte]`) porque
            # _contexto_expresivo_familia() resolvió sus rangos contra ESE mismo score --
            # ver _familias_de_partes() para por qué no alcanza con la parte puntual.
            offset_en_score = float(el.getOffsetInHierarchy(score))
            velocity_nota = velocity_funcs[idx_parte](offset_en_score)
            es_staccato = any(isinstance(a, music21.articulations.Staccato) for a in el.articulations)
            es_accent = any(isinstance(a, (music21.articulations.Accent, music21.articulations.StrongAccent)) for a in el.articulations)
            if es_accent:
                velocity_nota = min(1.0, velocity_nota + 0.25)
            es_fermata = any(isinstance(e, music21.expressions.Fermata) for e in el.expressions)
            # Un calderón de barra afecta a TODO lo que sigue sonando hasta el final del
            # compás -- no solo la nota que ataca justo en el último pulso, también una nota
            # más larga (ej. una redonda) atacada antes que sigue sonando hasta la barra.
            if es_ultima_ocurrencia_fermata_barra and duracion_compas is not None:
                if float(offset_en_compas) + float(duracion) >= float(duracion_compas) - 1e-6:
                    es_fermata = True

            for g in graces_pendientes:
                eventos.append({
                    'paso_ejecucion': paso_ejecucion, 'compas_impreso': compas_num, 'paso_en_compas': paso_en_compas,
                    'offset_global': offset_global_evento,
                    'pitch': g['pitch'], 'ps': g['ps'], 'duracion_ql': 0.25, 'es_grace': True,
                    'es_ligadura_continuacion': False,
                })
            graces_pendientes = []

            alturas_de_este_elemento = set()
            for p in pitches:
                # Un mismo Chord de music21 puede traer la MISMA altura escrita dos veces
                # (doblado de octava/unísono dentro de un mismo acorde -- notación real de
                # piano; confirmado empíricamente que music21 NO deduplica esto solo:
                # Chord(['C4','E4','G4','C4']).pitches trae las dos C4). Sin este chequeo,
                # esa altura entraba dos veces con el mismo offset -- el frontend terminaba
                # disparando la misma nota dos veces en el mismo instante exacto, y Tone.js
                # tira "Start time must be strictly greater than previous start time" en el
                # segundo trigger (mata ESE trigger nada más, pero como consecuencia esa
                # nota ni suena ni se ilumina). Es la MISMA tecla física -- se descarta el
                # duplicado, se conserva el primero. Alcance deliberadamente angosto (solo
                # duplicados DENTRO del mismo elemento/acorde, no entre partes distintas):
                # un unísono legítimo entre dos manos son dos objetos Chord/Note distintos,
                # cada uno con su propia ligadura si la tuviera -- fusionarlos ahí requeriría
                # decidir de cuál de las dos conservar el estado de ligadura, sin evidencia
                # todavía de que haga falta. Ese caso, si existe, lo absorbe el frontend
                # (deduplica el disparo de audio por altura al agendar, sin tocar esta
                # secuencia) sin necesidad de resolverlo acá.
                if p.ps in alturas_de_este_elemento:
                    continue
                alturas_de_este_elemento.add(p.ps)

                clave = (idx_parte, p.ps)
                # duracion (el.duration.quarterLength) viene como fractions.Fraction para
                # cualquier valor no binario -- tresillos y demás tuplets, el caso real que
                # tumbaba este endpoint con un 500 (json.dumps no sabe serializar Fraction,
                # y el try/except de la vista solo cubre la construcción de `eventos`, no el
                # JsonResponse posterior). float() + round a 6 decimales acá, en el único
                # punto donde `duracion` entra a un evento, para que ningún campo del JSON
                # de salida pueda ser un Fraction -- 6 decimales alcanza para que un
                # Fraction(1,3) viaje estable como 0.333333 sin ruido de punto flotante en
                # la comparación de tolerancia (<0.01) que ya usa el frontend.
                duracion_json = round(float(duracion), 6)
                # Calderón: se estira la duración REAL sonada de esta nota (no solo el
                # timeline de lo que viene después, ver retraso_extra más abajo) -- sin esto
                # la nota sonaba a su duración escrita normal y quedaba un silencio antes de
                # que arrancara lo siguiente, en vez de la nota sosteniéndose. Mismo factor
                # fijo (+100%, "el doble") que retraso_extra, deliberadamente idéntico para
                # que el corrimiento de lo que sigue coincida exactamente con cuánto se
                # extendió el sonido de esta.
                if es_fermata:
                    duracion_json = round(duracion_json * 2, 6)
                if tie_tipo in ('stop', 'continue') and clave in ligadura_abierta:
                    ligadura_abierta[clave]['duracion_ql'] = round(ligadura_abierta[clave]['duracion_ql'] + duracion_json, 6)
                    eventos.append({
                        'paso_ejecucion': paso_ejecucion, 'compas_impreso': compas_num, 'paso_en_compas': paso_en_compas,
                        'offset_global': offset_global_evento,
                        'pitch': p.nameWithOctave, 'ps': p.ps, 'duracion_ql': duracion_json, 'es_grace': False,
                        'es_ligadura_continuacion': True,
                        'velocity': round(velocity_nota, 3), 'staccato': es_staccato, 'accent': es_accent, 'fermata': es_fermata,
                        'ornamento': ornamento_info,
                    })
                    if tie_tipo == 'stop':
                        del ligadura_abierta[clave]
                else:
                    nuevo_evento = {
                        'paso_ejecucion': paso_ejecucion, 'compas_impreso': compas_num, 'paso_en_compas': paso_en_compas,
                        'offset_global': offset_global_evento,
                        'pitch': p.nameWithOctave, 'ps': p.ps, 'duracion_ql': duracion_json, 'es_grace': False,
                        'es_ligadura_continuacion': False,
                        'velocity': round(velocity_nota, 3), 'staccato': es_staccato, 'accent': es_accent, 'fermata': es_fermata,
                        # Notas reales que hay que sonar en lugar de esta -- solo no-vacío
                        # si `el` tenía un símbolo de ornamento realizable (ver
                        # _realizar_ornamento_si_corresponde). El pitch/ps de arriba se
                        # deja intacto (la nota ORIGINAL, tal como está impresa) para que
                        # el resaltado visual del cursor siga encontrando la cabeza de nota
                        # correcta -- el frontend decide con esto si suena la nota simple o
                        # la secuencia realizada (ver construirEventosDesdeEjecucion()).
                        'ornamento': ornamento_info,
                    }
                    eventos.append(nuevo_evento)
                    if tie_tipo == 'start':
                        ligadura_abierta[clave] = nuevo_evento

            # Calderón: se estira la duración REAL de este elemento (no la escrita) y todo
            # lo que suena después queda corrido esa misma cantidad -- una sola vez por
            # elemento (chord/note), acá afuera del for de alturas, no una vez por cada
            # pitch del acorde. Factor fijo (+100% de su propia duración escrita, "el
            # doble"): un calderón no tiene una duración exacta definida en la partitura,
            # es una decisión interpretativa -- este es un valor razonable, no calculado.
            # Se acumula en retraso_pendiente_paso (ver arriba), no directo en retraso_extra,
            # por si otro elemento del MISMO paso también tiene calderón.
            if es_fermata:
                retraso_pendiente_paso = max(retraso_pendiente_paso, float(duracion))

        retraso_extra = round(retraso_extra + retraso_pendiente_paso, 6)

        if duracion_compas is not None:
            offset_global += duracion_compas

    # Flush final de graces que nunca encontraron una nota real después (ver el
    # comentario de graces_pendientes más arriba) -- son literalmente las últimas notas
    # de la pieza (ej. un trino cuyo cierre es el último gesto antes del silencio final).
    # Usan su propio paso_ejecucion/compas_num/paso_en_compas/offset_global_evento
    # guardado al momento de encontrarlas, porque acá no hay ninguna nota real de la cual
    # tomarlos prestados.
    for g in graces_pendientes:
        eventos.append({
            'paso_ejecucion': g['paso_ejecucion'], 'compas_impreso': g['compas_num'], 'paso_en_compas': g['paso_en_compas'],
            'offset_global': g['offset_global_evento'],
            'pitch': g['pitch'], 'ps': g['ps'], 'duracion_ql': 0.25, 'es_grace': True,
            'es_ligadura_continuacion': False,
        })

    # Ancla cada cambio de tempo a un offset_global real (ver offset_global_por_compas más
    # arriba) -- si el compás donde vive la marca no llegó a sonar (raro: pasaría solo si
    # la marca está en una parte cuyo compás nunca aparece en la secuencia canónica de
    # ninguna parte), se descarta en vez de mandar un offset inventado.
    cambios_tempo_resueltos = []
    for c in cambios_tempo:
        base = offset_global_por_compas.get(c['compas'])
        if base is None:
            continue
        cambios_tempo_resueltos.append({
            'offset_global': round(base + c['offset_en_compas'], 6),
            'tipo': c['tipo'], 'texto': c['texto'],
        })
    cambios_tempo_resueltos.sort(key=lambda c: c['offset_global'])

    return eventos, cambios_tempo_resueltos, saltos_repeticion


@login_required
def biblioteca_secuencia_ejecucion(request, score_id):
    """
    Secuencia de reproducción en orden de EJECUCIÓN (repeticiones/voltas expandidas,
    grace notes incluidas), para que biblioteca_play.html no dependa únicamente del
    orden IMPRESO que entrega el cursor de OSMD. Ver el plan de la sesión que lo
    introdujo para el detalle de la investigación con music21.
    """
    sheet = get_object_or_404(SheetMusic, id=score_id)
    try:
        score = music21.converter.parse(sheet.xml_file.path)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'No se pudo leer el archivo: {e}'})

    if score.recurse().getElementsByClass(music21.repeat.RepeatExpression):
        # D.C./D.S./Fine/Coda: verificado que expandRepeats() renumera los compases
        # repetidos en vez de conservar el número impreso (a diferencia de
        # bar.Repeat+RepeatBracket) -- rompe el ancla compas_impreso. No se intenta.
        return JsonResponse({'status': 'sin_soporte', 'motivo': 'repeticion_compleja'})

    try:
        eventos, cambios_tempo, saltos_repeticion = _eventos_ejecucion(score, sheet.xml_file)
    except Exception as e:
        return JsonResponse({'status': 'sin_soporte', 'motivo': f'expansion_fallo: {e}'})

    try:
        return JsonResponse({
            'status': 'success', 'eventos': eventos, 'cambios_tempo': cambios_tempo,
            'saltos_repeticion': saltos_repeticion,
        })
    except TypeError as e:
        # Red de seguridad: json.dumps corre DENTRO del constructor de JsonResponse, fuera
        # del try/except de arriba -- un campo no serializable (el caso real ya visto:
        # fractions.Fraction de un tresillo colándose en duracion_ql antes del fix de más
        # arriba) escapaba como un 500 crudo de Django en vez de cualquiera de los
        # 'sin_soporte' ya manejados. Si algún campo nuevo se cuela sin convertir en el
        # futuro, esto lo convierte en un fallback prolijo -- nunca una pieza que deja de
        # reproducirse por un error no capturado.
        return JsonResponse({'status': 'sin_soporte', 'motivo': f'serializacion_fallo: {e}'})


@login_required
def record_attempt(request, game_slug):
    if request.method == 'POST':
        try:
            game = Game.objects.get(slug=game_slug)
            data = json.loads(request.body)
            presented_question = data.get('presented_question')
            guessed_answer = data.get('guessed_answer')
            is_correct = data.get('is_correct')
            response_time_ms = data.get('response_time_ms')
            
            Attempt.objects.create(
                user=request.user,
                game=game,
                presented_question=presented_question,
                guessed_answer=guessed_answer,
                is_correct=is_correct,
                response_time_ms=response_time_ms
            )

            score, _ = Score.objects.get_or_create(user=request.user, game=game)
            score.total_answers += 1
            
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            today = timezone.localdate()
            if profile.last_active_date != today:
                if profile.last_active_date and (today - profile.last_active_date).days == 1:
                    profile.current_daily_streak += 1
                else:
                    profile.current_daily_streak = 1
                
                if profile.current_daily_streak > profile.max_daily_streak:
                    profile.max_daily_streak = profile.current_daily_streak
                profile.last_active_date = today

            xp_gain = 0
            if is_correct:
                score.correct_answers += 1
                score.current_streak += 1
                score.total_points += 10 + (score.current_streak * 2)
                if score.current_streak > score.max_streak:
                    score.max_streak = score.current_streak
                
                xp_gain = 10
                if score.game.slug == 'dictado-melodico':
                    path_slug = 'trainer_dictado_melodico'
                elif score.game.slug == 'lectura-musical':
                    path_slug = 'trainer_lectura_musical'
                else:
                    path_slug = 'trainer_' + score.game.slug.replace('-', '_')
                if score.current_streak == 10:
                    xp_gain += 50
                elif score.current_streak == 5:
                    xp_gain += 25
            else:
                score.current_streak = 0
                xp_gain = 2
            
            profile.total_xp += xp_gain
            profile.user_level = get_user_level_for_xp(profile.total_xp)
            
            lvl_info = score.level_info
            score.level = lvl_info['level']
            
            profile.save()
            score.save()
            check_achievements(request.user)
            
            stats_data = get_game_stats(request.user, game)

            return JsonResponse({
                'status': 'success',
                'current_streak': score.current_streak,
                'max_streak': score.max_streak,
                'total_points': score.total_points,
                'level': score.level,
                'accuracy': score.accuracy,
                'incorrect_answers': stats_data['incorrect_answers'],
                'avg_time': stats_data['avg_time'],
                'hardest': stats_data['hardest'],
                'xp_gained': xp_gain,
                'user_level': profile.user_level,
                'level_info': lvl_info
            })
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=405)

@login_required
def add_sheet_marker(request, score_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            sheet = get_object_or_404(SheetMusic, id=score_id)
            measure = data.get('measure')
            text = data.get('text')
            
            from .models import SheetMarker
            SheetMarker.objects.create(
                user=request.user,
                sheet_music=sheet,
                measure=measure,
                text=text
            )
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid request'}, status=400)

@login_required
def add_sheet_note(request, score_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            sheet = get_object_or_404(SheetMusic, id=score_id)
            text = data.get('text')
            
            from .models import SheetNote
            SheetNote.objects.create(
                user=request.user,
                sheet_music=sheet,
                text=text
            )
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid request'}, status=400)

@login_required
def playlists_list(request):
    from .models import Playlist
    if request.method == 'POST':
        name = request.POST.get('name')
        if name:
            Playlist.objects.create(user=request.user, name=name)
        return redirect('playlists_list')
        
    playlists = Playlist.objects.filter(user=request.user)
    return render(request, 'trainer/playlists_list.html', {'playlists': playlists})

@login_required
def playlist_add_sheet(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            playlist_id = data.get('playlist_id')
            score_id = data.get('score_id')
            
            from .models import Playlist, PlaylistSheet
            playlist = get_object_or_404(Playlist, id=playlist_id, user=request.user)
            sheet = get_object_or_404(SheetMusic, id=score_id)
            
            last_order = playlist.items.count()
            PlaylistSheet.objects.create(playlist=playlist, sheet_music=sheet, order=last_order + 1)
            
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid request'}, status=400)

@login_required
def save_rehearsal_config(request, score_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            from .models import RehearsalConfig, SheetMusic
            sheet = get_object_or_404(SheetMusic, id=score_id)
            config = RehearsalConfig.objects.create(
                user=request.user,
                sheet_music=sheet,
                name=data.get('name', 'Mi Ensayo'),
                start_measure=int(data.get('start_measure', 1)),
                end_measure=int(data.get('end_measure', 1)),
                start_bpm=int(data.get('start_bpm', 60)),
                end_bpm=int(data.get('end_bpm', 100)),
                bpm_step=int(data.get('bpm_step', 5))
            )
            return JsonResponse({'status': 'success', 'config_id': config.id})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=400)

@login_required
def log_rehearsal_session(request, score_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            from .models import RehearsalLog, RehearsalConfig, SheetMusic
            sheet = get_object_or_404(SheetMusic, id=score_id)
            config_id = data.get('config_id')
            config = RehearsalConfig.objects.filter(id=config_id).first() if config_id else None
            
            RehearsalLog.objects.create(
                user=request.user,
                sheet_music=sheet,
                rehearsal_config=config,
                repetitions_done=int(data.get('repetitions', 0)),
                time_spent_seconds=int(data.get('time_spent', 0)),
                max_bpm_reached=int(data.get('max_bpm', 0))
            )
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=400)

@login_required
def proyectos_list(request):
    from .models import MusicalProject
    proyectos = MusicalProject.objects.filter(user=request.user).order_by('-last_practice')
    return render(request, 'trainer/proyectos_list.html', {'proyectos': proyectos})

@login_required
def proyecto_detail(request, project_id):
    from .models import MusicalProject
    proyecto = get_object_or_404(MusicalProject, id=project_id, user=request.user)
    return render(request, 'trainer/proyecto_detail.html', {'proyecto': proyecto})

@login_required
def api_create_project(request, score_id):
    if request.method == 'POST':
        try:
            from .models import MusicalProject, SheetMusic
            sheet = get_object_or_404(SheetMusic, id=score_id)
            proyecto, created = MusicalProject.objects.get_or_create(
                user=request.user,
                sheet_music=sheet,
                defaults={'status': 'ACTIVE'}
            )
            return JsonResponse({'status': 'success', 'project_id': proyecto.id})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=400)

# @csrf_exempt deliberado, NO un descuido: se llama exclusivamente vía
# navigator.sendBeacon() en el handler de beforeunload de biblioteca_play.html, que por
# diseño del navegador no permite mandar headers custom (no hay forma de adjuntar
# X-CSRFToken a un sendBeacon). Impacto de un CSRF forjado acá es bajo -- la vista ya
# filtra user=request.user (get_object_or_404 más abajo), así que lo peor que logra un
# atacante es pisar el last_measure/last_tempo del propio proyecto de la víctima; no
# hay alcance a datos de otro usuario ni gasto de crédito. Mismo criterio que
# log_study_session -- ver el comentario ahí para la decisión completa.
@csrf_exempt
@login_required
def api_update_project_state(request, project_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            from .models import MusicalProject
            proyecto = get_object_or_404(MusicalProject, id=project_id, user=request.user)
            if 'last_measure' in data:
                proyecto.last_measure = int(data['last_measure'])
            if 'last_tempo' in data:
                proyecto.last_tempo = int(data['last_tempo'])
            proyecto.save()
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=400)

@login_required
def api_update_project_section(request, project_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            from .models import MusicalProject, ProjectSection
            proyecto = get_object_or_404(MusicalProject, id=project_id, user=request.user)
            start_m = int(data.get('start_measure', 1))
            end_m = int(data.get('end_measure', 1))
            status = data.get('status', 'IN_PROGRESS')
            
            section, created = ProjectSection.objects.update_or_create(
                project=proyecto, start_measure=start_m, end_measure=end_m,
                defaults={'status': status}
            )
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=400)

@login_required
def midi_trainer_hub(request):
    # Acceso de cada sección premium del hub, calculado acá (nunca en el
    # template) -- SECCIONES_PREMIUM_MIDI_HUB es la única lista a tocar
    # para sumar una sección nueva (ej. un futuro "Juegos MIDI" premium)
    # sin reescribir esta vista ni el template; ver esa constante y
    # _tiene_acceso_feature() más abajo.
    acceso_secciones = {
        clave: _tiene_acceso_feature(request.user, feature_codigo)
        for clave, feature_codigo in SECCIONES_PREMIUM_MIDI_HUB.items()
    }
    return render(request, 'trainer/midi_hub.html', {'acceso_secciones': acceso_secciones})

@login_required
def midi_game_chords(request):
    return render(request, 'trainer/midi_game_chords.html')

@login_required
def api_log_midi_game(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            from .models import MidiGameSession, MidiChordStat
            
            # Registrar sesión
            score = data.get('score', 0)
            xp = data.get('xp', 0)
            duration = data.get('duration_seconds', 0)
            game_type = data.get('game_type', 'chord_identification')
            
            MidiGameSession.objects.create(
                user=request.user,
                game_type=game_type,
                score=score,
                xp_earned=xp,
                duration_seconds=duration
            )

            # Actualizar stats de acordes
            stats = data.get('chord_stats', [])
            for stat in stats:
                chord_name = stat.get('chord')
                is_correct = stat.get('correct', False)
                time_ms = stat.get('time_ms', 0)
                
                c_stat, _ = MidiChordStat.objects.get_or_create(user=request.user, chord_name=chord_name)
                if is_correct:
                    c_stat.correct_count += 1
                else:
                    c_stat.incorrect_count += 1
                
                # Simple moving average for time
                total_plays = c_stat.correct_count + c_stat.incorrect_count
                c_stat.avg_response_time_ms = ((c_stat.avg_response_time_ms * (total_plays - 1)) + time_ms) // total_plays
                
                if c_stat.correct_count > 10 and (c_stat.correct_count / total_plays) > 0.8:
                    c_stat.is_mastered = True
                    c_stat.is_problematic = False
                elif c_stat.incorrect_count > 5 and (c_stat.incorrect_count / total_plays) > 0.5:
                    c_stat.is_mastered = False
                    c_stat.is_problematic = True
                    
                c_stat.save()

            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    return JsonResponse({'status': 'error'}, status=400)


# Círculo de Quintas interactivo (sección Armonía). Primer uso real de
# pagos.access.tiene_acceso() desde trainer/views.py -- ver el hallazgo en
# CLAUDE.md: ninguna otra vista de trainer llama hoy a tiene_acceso(), así
# que esta Feature tiene que crearse a mano en el admin (codigo='armonia')
# antes de que cualquier usuario pueda acceder, sea gratis o pago.
FEATURE_CODIGO_ARMONIA = 'armonia'


def _tiene_acceso_feature(usuario, feature_codigo):
    """
    Única función que resuelve acceso a una Feature por su código -- usada
    tanto por cada vista/endpoint gateado individualmente (midi_armonia,
    api_midi_armonia_analizar) como por midi_trainer_hub() para decidir qué
    tiles mostrar con candado. Generalizada a partir de la que antes era
    _tiene_acceso_armonia(), ahora un simple alias -- agregar una sección
    premium nueva no pide repetir esta lógica, solo sumar su entrada a
    SECCIONES_PREMIUM_MIDI_HUB (para el hub) y llamar a esta función con su
    propio código de Feature (para su vista/endpoint).
    """
    from pagos.access import tiene_acceso
    from pagos.models import Feature
    feature = Feature.objects.filter(codigo=feature_codigo).first()
    if feature is None:
        # Feature todavía no creada en el admin -- nadie tiene acceso hasta
        # que se configure (nunca "abierta por error" mientras falta el paso
        # operativo), pero sí queda logueado para que se note la omisión.
        logger.warning(
            "_tiene_acceso_feature: no existe Feature(codigo='%s') en la base -- "
            "nadie tiene acceso hasta crearla en el admin.",
            feature_codigo,
        )
        return False
    return tiene_acceso(usuario, feature=feature)


def _tiene_acceso_armonia(usuario):
    return _tiene_acceso_feature(usuario, FEATURE_CODIGO_ARMONIA)


# Secciones premium mostradas como tile en midi_hub.html, por clave de
# template -> código de Feature. Única lista a tocar para sumar una
# sección nueva (ej. un futuro "Juegos MIDI" premium) al candado genérico
# del hub -- ver midi_trainer_hub() y el bloque correspondiente en
# midi_hub.html.
SECCIONES_PREMIUM_MIDI_HUB = {
    'armonia': FEATURE_CODIGO_ARMONIA,
}


@login_required
def midi_armonia(request):
    # Mismo criterio que tema_detail (cursos): sin acceso se muestra la
    # pantalla de acceso requerido con 403, no un redirect silencioso al
    # hub -- un redirect con mensaje flash es indistinguible, para quien lo
    # sufre, de "esto se rompió" (sin curso/plan al que volver desde ahí,
    # a diferencia de cursos). No se pasa `curso` al contexto (esto no es
    # un Tema) -- la plantilla ya maneja ese caso mostrando solo el link al
    # panel.
    if not _tiene_acceso_armonia(request.user):
        return render(request, 'pagos/acceso_requerido.html', status=403)
    return render(request, 'trainer/midi_armonia.html')


@login_required
def api_midi_armonia_analizar(request):
    """
    Endpoint sin estado (decisión f del plan): el cliente manda la lista
    COMPLETA de acordes tocados en la sesión (uno por acorde, en orden, como
    listas de números de nota MIDI) y el servidor recalcula todo desde cero
    -- nunca se persiste nada de esto. Ver el contrato de datos completo y
    circulo_quintas.procesar_sesion() para la lógica real.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido.'}, status=405)

    if not _tiene_acceso_armonia(request.user):
        return JsonResponse({'status': 'error', 'message': 'No tenés acceso a esta sección.'}, status=403)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'JSON inválido.'}, status=400)

    acordes = data.get('acordes')
    forma_valida = isinstance(acordes, list) and all(
        isinstance(acorde, list) and all(isinstance(p, int) for p in acorde)
        for acorde in acordes
    )
    if not forma_valida:
        return JsonResponse({
            'status': 'error',
            'message': "'acordes' tiene que ser una lista de listas de números de nota MIDI.",
        }, status=400)

    # CAPA 2 (relaciones desde una tonalidad de referencia, ver
    # circulo_quintas.relaciones_desde_tonica): opcional -- el cliente la
    # manda cuando el usuario clickeó un sector del círculo para elegirla
    # como referencia (ver CLAUDE.md). Si no viene, el servidor aplica el
    # valor por defecto (primer acorde de la sesión, si es tríada mayor o
    # menor) -- nunca se rechaza la request por faltar este campo.
    tonica_referencia_raw = data.get('tonica_referencia')
    tonica_referencia_cliente = None
    if tonica_referencia_raw is not None:
        posicion_valida = (
            isinstance(tonica_referencia_raw, dict)
            and isinstance(tonica_referencia_raw.get('posicion'), int)
            and not isinstance(tonica_referencia_raw.get('posicion'), bool)
            and 0 <= tonica_referencia_raw.get('posicion') <= 11
            and tonica_referencia_raw.get('modo') in ('mayor', 'menor')
        )
        if not posicion_valida:
            return JsonResponse({
                'status': 'error',
                'message': "'tonica_referencia' tiene que ser {posicion: 0-11, modo: 'mayor'|'menor'} o no venir.",
            }, status=400)
        tonica_referencia_cliente = {
            'posicion': tonica_referencia_raw['posicion'],
            'modo': tonica_referencia_raw['modo'],
        }

    try:
        from .circulo_quintas import procesar_sesion
        resultado = procesar_sesion(acordes, tonica_referencia_cliente)
    except Exception as e:
        logger.warning("api_midi_armonia_analizar: error procesando la sesión: %s", e)
        return JsonResponse({'status': 'error', 'message': 'No se pudo procesar la sesión.'}, status=400)

    return JsonResponse({'status': 'success', **resultado})
