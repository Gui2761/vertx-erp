from django.urls import path
from . import views

app_name = 'ordens'
urlpatterns = [
    path('', views.lista, name='lista'),
    path('nova/', views.criar, name='criar'),
    path('nova/cliente/', views.cliente_basico, name='cliente_basico'),
    path('api/equipamento-rapido/', views.equipamento_rapido, name='equipamento_rapido'),
    path('<int:pk>/', views.detalhe, name='detalhe'),
    path('<int:pk>/regularizar-vinculo/', views.regularizar_vinculo, name='regularizar_vinculo'),
    path('<int:pk>/editar/', views.editar, name='editar'),
    path('<int:pk>/iniciar/', views.iniciar, name='iniciar'),
    path('<int:pk>/transicionar/', views.transicionar, name='transicionar'),
    path('<int:pk>/visitas/iniciar/', views.nova_visita, name='nova_visita'),
    path('<int:pk>/concluir-atividade/', views.concluir_atividade, name='concluir_atividade'),
    path('<int:pk>/termos/<str:tipo>/', views.termo_equipamento, name='termo_equipamento'),
    path('<int:pk>/termos/<int:termo_id>/pdf/', views.termo_pdf, name='termo_pdf'),
    path('<int:pk>/fotos/adicionar/', views.foto_adicionar, name='foto_adicionar'),
    path('<int:pk>/fotos/<int:foto_id>/', views.foto, name='foto'),
    path('<int:pk>/preparar/', views.preparar, name='preparar'),
    path('<int:pk>/conferencia/<str:token>/', views.conferencia, name='conferencia'),
    path('<int:pk>/finalizar/', views.finalizar, name='finalizar'),
    path('<int:pk>/reabrir/', views.reabrir, name='reabrir'),
    path('<int:pk>/assinaturas/<int:assinatura_id>/imagem/', views.assinatura_imagem, name='assinatura_imagem'),
    path('<int:pk>/assinaturas/<int:assinatura_id>/pdf/', views.pdf, name='pdf'),
]
